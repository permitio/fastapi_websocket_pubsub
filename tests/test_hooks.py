"""A server with its own rules works from public names, across a backbone outage."""

import ast
import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import custom_server
import pytest
from custom_server import CustomServer, Notifier
from fake_backbone import Backbone, make_bridge, until
from fastapi import WebSocket
from wire_peer import open_peer

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

    from fastapi_websocket_pubsub import EventBroadcaster


def bridge_to(backbone: Backbone, **options: Any) -> "Callable[[Notifier], EventBroadcaster]":
    return lambda notifier: make_bridge(backbone, notifier=notifier, **options)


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
    server = CustomServer(bridge_to(Backbone()))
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
    first, second = CustomServer(bridge_to(backbone)), CustomServer(bridge_to(backbone))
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

        backbone.restore()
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
    server = CustomServer(bridge_to(backbone, settle_seconds=0.3))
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
        backbone.restore()
        await until(lambda: not server.bridge.in_gap)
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
    server = CustomServer(bridge_to(backbone, max_retries=2))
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
