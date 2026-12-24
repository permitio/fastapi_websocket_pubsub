"""Two servers that share events through a real Postgres or Redis.

The services in docker-compose.yaml provide both. Run with `pytest -m integration`.
"""

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from uuid import uuid4

import asyncpg
import pytest
from broadcaster._backends.postgres import PostgresBackend
from broadcaster._backends.redis import RedisBackend
from redis.asyncio import Connection, Redis
from released_peer import connected, publish

from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint, WebSocketRpcEventNotifier

if TYPE_CHECKING:
    from fastapi import FastAPI

pytestmark = pytest.mark.integration

POSTGRES_URL = os.getenv(
    "PUBSUB_POSTGRES_URL", "postgres://postgres:postgres@127.0.0.1:5432/pubsub"
)
REDIS_URL = os.getenv("PUBSUB_REDIS_URL", "redis://127.0.0.1:6379")


@dataclass(frozen=True)
class Broker:
    """A broker, as one test uses it."""

    url: str
    channel: str
    # Ends the connections of the test, and only those. Returns how many there were.
    cut: Callable[[], Awaitable[int]]


@asynccontextmanager
async def use_postgres(name: str) -> AsyncGenerator[Broker]:
    admin = await asyncpg.connect(POSTGRES_URL)

    async def cut() -> int:
        ended = await admin.fetch(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = $1",
            name,
        )
        return len(ended)

    try:
        yield Broker(f"{POSTGRES_URL}?application_name={name}", name, cut)
    finally:
        await admin.close()
        # The backend leaves the pool of an event loop open.
        for shared in PostgresBackend._pools.values():
            if shared.pool is not None:
                shared.pool.terminate()
        PostgresBackend._pools.clear()


@asynccontextmanager
async def use_redis(name: str) -> AsyncGenerator[Broker]:
    new_connection = RedisBackend._new_connection

    def new_named_connection(backend: RedisBackend) -> Connection:
        connection = new_connection(backend)
        connection.client_name = name
        return connection

    async with Redis.from_url(REDIS_URL, decode_responses=True) as admin:

        async def cut() -> int:
            own = [client for client in await admin.client_list() if client["name"] == name]
            for client in own:
                await admin.client_kill_filter(_id=client["id"])
            return len(own)

        with pytest.MonkeyPatch.context() as patch:
            # The URL cannot name the connections.
            patch.setattr(RedisBackend, "_new_connection", new_named_connection)
            yield Broker(REDIS_URL, name, cut)


@pytest.fixture(params=["postgres", "redis"])
async def broker(request: pytest.FixtureRequest) -> AsyncGenerator[Broker]:
    use = use_postgres if request.param == "postgres" else use_redis
    async with use(f"pubsub-test-{uuid4().hex}") as broker:
        yield broker


@dataclass(frozen=True)
class Server:
    endpoint: PubSubEndpoint
    bridge: EventBroadcaster
    uri: str


@pytest.fixture
def servers(app: "FastAPI", uri: str, broker: Broker) -> tuple[Server, Server]:
    """Serve two endpoints that have only the broker in common."""

    def serve(path: str) -> Server:
        bridge = EventBroadcaster(
            broker.url,
            WebSocketRpcEventNotifier(),
            channel=broker.channel,
            backoff_min=0.05,
            backoff_max=0.2,
            settle_seconds=1,
        )
        endpoint = PubSubEndpoint(broadcaster=bridge)
        endpoint.register_route(app, path)
        return Server(endpoint, bridge, uri.replace("/pubsub", path))

    return serve("/one"), serve("/two")


async def test_an_event_reaches_the_clients_of_both_servers(servers: tuple[Server, Server]) -> None:
    one, two = servers
    data = {"text": "こんにちは 'quoted'", "numbers": [1, 2.5, None]}
    async with (
        connected(one.uri, ["orders"]) as (_, near),
        connected(two.uri, ["orders"]) as (_, far),
        connected(one.uri) as (publisher, _),
    ):
        assert await publish(publisher, "orders", data)
        # A second copy of the first event would arrive before this one.
        assert await publish(publisher, "orders", "last")
        expected = [["orders", data], ["orders", "last"]]
        assert await near.take(2) == expected
        assert await far.take(2) == expected


async def test_events_of_an_outage_arrive_in_order_and_reconnect_hooks_run(
    servers: tuple[Server, Server], broker: Broker
) -> None:
    one, two = servers
    lost: asyncio.Queue[str] = asyncio.Queue()
    back: asyncio.Queue[str] = asyncio.Queue()
    disconnects: list[object] = []

    async def on_disconnect(channel: object) -> None:
        disconnects.append(channel)

    async with (
        connected(one.uri, ["orders"], on_disconnect=[on_disconnect]),
        connected(two.uri, ["orders"], on_disconnect=[on_disconnect]) as (_, far),
        asyncio.timeout(20),
    ):
        for name, server in (("one", one), ("two", two)):
            server.bridge.on_disconnect(partial(lost.put, name))
            server.bridge.on_reconnect(partial(back.put, name))
        await one.endpoint.publish("orders", "before")
        assert await far.take(1) == [["orders", "before"]]
        # Each server has at least the connection of its reader.
        assert await broker.cut() >= 2
        assert {await lost.get(), await lost.get()} == {"one", "two"}
        for number in range(50):
            await one.endpoint.publish("orders", number)
        assert far.events.empty()
        assert await far.take(50) == [["orders", number] for number in range(50)]
        assert {await back.get(), await back.get()} == {"one", "two"}
        await one.endpoint.publish("orders", "after")
        assert await far.take(1) == [["orders", "after"]]
    assert back.empty()
    # Each client left once, at the end.
    assert len(disconnects) == 2


async def test_events_of_each_publisher_arrive_in_order(servers: tuple[Server, Server]) -> None:
    one, two = servers
    publishers = {"a": one, "b": one, "c": one, "d": two, "e": two, "f": two}
    count = 50

    async def publish_all(topic: str, server: Server) -> None:
        async with connected(server.uri) as (client, _):
            for number in range(count):
                # In the background, so that several events of one publisher wait for the broker.
                assert await publish(client, topic, number, sync=False)

    async with (
        connected(one.uri, list(publishers)) as (_, first),
        connected(two.uri, list(publishers)) as (_, second),
        asyncio.TaskGroup() as tasks,
    ):
        for topic, server in publishers.items():
            tasks.create_task(publish_all(topic, server))
        for inbox in (first, second):
            received = await inbox.take(count * len(publishers))
            # Sorting by topic alone keeps the order in which the events of each one arrived.
            assert sorted(received, key=lambda event: str(event[0])) == [
                [topic, number] for topic in publishers for number in range(count)
            ]
