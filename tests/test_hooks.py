"""A server with its own rules works from public names, across a backbone outage."""

import ast
import asyncio
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

import custom_server
import pytest
from broadcaster import Broadcast, Event
from custom_server import CustomServer, Notifier
from fastapi import WebSocket
from wire_peer import open_peer

from fastapi_websocket_pubsub import EventBroadcaster

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from fastapi import FastAPI


class Backbone:
    """An in-memory broker shared by servers, which a test can cut and restore."""

    def __init__(self) -> None:
        self.up = True
        self.readers: set[asyncio.Queue[Event | None]] = set()

    def cut(self) -> None:
        self.up = False
        for reader in self.readers:
            reader.put_nowait(None)

    def bridge(
        self, notifier: Notifier, *, max_retries: int = 0, settle_seconds: float = 0
    ) -> EventBroadcaster:
        transport = cast("type[Broadcast]", cast("object", partial(BackboneConnection, self)))
        return EventBroadcaster(
            "memory://",
            notifier,
            broadcast_type=transport,
            max_retries=max_retries,
            backoff_min=0.01,
            backoff_max=0.02,
            settle_seconds=settle_seconds,
        )


class BackboneConnection:
    """The part of Broadcast that a bridge uses."""

    def __init__(self, backbone: Backbone, _url: str) -> None:
        self.backbone = backbone

    async def connect(self) -> None:
        if not self.backbone.up:
            raise ConnectionError

    async def disconnect(self) -> None:
        pass

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    async def publish(self, channel: str, message: str) -> None:
        await self.connect()
        for reader in self.backbone.readers:
            reader.put_nowait(Event(channel, message))

    @asynccontextmanager
    async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
        assert channel
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        self.backbone.readers.add(queue)
        try:
            yield self._events(queue)
        finally:
            self.backbone.readers.discard(queue)

    @staticmethod
    async def _events(queue: asyncio.Queue[Event | None]) -> "AsyncIterator[Event]":
        while (event := await queue.get()) is not None:
            yield event


def serve(app: "FastAPI", server: CustomServer, path: str = "/pubsub") -> None:
    @app.websocket(path + "/{tenant}/{role}")
    async def route(websocket: WebSocket, tenant: str, role: str) -> None:
        await server.serve(websocket, tenant, role)


@pytest.mark.parametrize(
    ("method", "topics", "reason"),
    [
        ("subscribe", ["acme:orders", "other:orders"], "a topic belongs to another tenant"),
        ("subscribe", ["acme:a", "acme:b", "acme:c"], "a client may hold 2 topics"),
        ("publish", ["acme:orders"], "the token does not allow publishing"),
    ],
)
async def test_a_client_learns_which_rule_refused_it(
    app: "FastAPI", uri: str, method: str, topics: list[str], reason: str
) -> None:
    server = CustomServer(Backbone().bridge)
    serve(app, server)
    async with open_peer(f"{uri}/acme/reader") as peer:
        await peer.send(method, topics=topics)
        assert await peer.closed() == (1008, reason)
        async with asyncio.timeout(5):
            assert await server.closed.get() == (1008, reason)


async def test_publications_freeze_in_a_gap_and_clients_resync_after_it(
    app: "FastAPI", uri: str
) -> None:
    backbone = Backbone()
    first, second = CustomServer(backbone.bridge), CustomServer(backbone.bridge)
    serve(app, first)
    serve(app, second, "/pubsub/second")
    lost = asyncio.Event()

    async def on_lost() -> None:
        lost.set()

    first.bridge.on_disconnect(on_lost)
    second_uri = f"{uri}/second/acme"
    async with (
        open_peer(f"{uri}/acme/reader") as near,
        open_peer(f"{second_uri}/reader") as far,
        open_peer(f"{uri}/acme/source") as near_source,
    ):
        for peer in (near, far):
            assert await peer.call("subscribe", topics=["acme:orders"]) is True
        async with open_peer(f"{second_uri}/source") as source:
            assert await source.call("publish", topics=["acme:orders"], data="live") is True
        for peer in (near, far):
            assert await peer.event() == ("acme:orders", "live")

        backbone.cut()
        async with asyncio.timeout(5):
            await lost.wait()
        await first.publish("acme:orders", "frozen")
        assert first.frozen == 1
        frozen = await near_source.call("publish", topics=["acme:orders"], data="frozen")
        assert frozen is False
        for peer in (near, far):
            assert await peer.call("ping") == "pong"
            assert peer.events.empty()

        backbone.up = True
        for peer in (near, far):
            assert (await peer.closed())[0] == 1012
    async with open_peer(f"{uri}/acme/reader") as near:
        assert await near.call("subscribe", topics=["acme:orders"]) is True
        assert not first.bridge.in_gap
        await second.notify("acme:orders", "after")
        assert await near.event() == ("acme:orders", "after")
    assert first.peer_notifier.delivered == 2


async def test_publications_stay_frozen_until_the_clients_were_told_to_resync(
    app: "FastAPI", uri: str
) -> None:
    backbone = Backbone()
    server = CustomServer(partial(backbone.bridge, settle_seconds=0.3))
    serve(app, server)
    lost = asyncio.Event()

    async def on_lost() -> None:
        lost.set()

    server.bridge.on_disconnect(on_lost)
    async with open_peer(f"{uri}/acme/reader") as peer:
        assert await peer.call("subscribe", topics=["acme:orders"]) is True
        backbone.cut()
        async with asyncio.timeout(5):
            await lost.wait()
            backbone.up = True
            while server.bridge.in_gap:  # noqa: ASYNC110 - the bridge has no event for this.
                await asyncio.sleep(0.01)
        await server.publish("acme:orders", "too early")
        assert (await peer.closed())[0] == 1012
        assert peer.events.empty()
    assert server.frozen == 1
    async with open_peer(f"{uri}/acme/reader") as peer:
        assert await peer.call("subscribe", topics=["acme:orders"]) is True
        await server.publish("acme:orders", "after")
        assert await peer.event() == ("acme:orders", "after")


async def test_clients_try_again_later_when_the_bridge_gave_up(app: "FastAPI", uri: str) -> None:
    backbone = Backbone()
    server = CustomServer(partial(backbone.bridge, max_retries=2))
    serve(app, server)
    async with open_peer(f"{uri}/acme/reader") as peer:
        assert await peer.call("subscribe", topics=["acme:orders"]) is True
        backbone.cut()
        assert await peer.closed() == (1013, "the server lost its broadcaster")
        async with asyncio.timeout(5):
            await server.closed.get()
    assert server.connections.active_connections == []


def test_the_custom_server_uses_only_public_names() -> None:
    tree = ast.parse(Path(custom_server.__file__).read_text())
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert {name for name in attributes if name.startswith("_")} == {"__init__"}
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    libraries = {str(module) for module in modules if "websocket" in str(module)}
    assert libraries == {"fastapi_websocket_pubsub", "fastapi_websocket_rpc"}
