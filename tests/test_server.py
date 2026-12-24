"""Server behavior as seen by a peer that speaks the wire format directly."""

import asyncio
import gc
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc import (
    RpcRefusedError,
)
from typing_extensions import override
from wire_peer import open_peer

from fastapi_websocket_pubsub import (
    EventNotifier,
    PubSubEndpoint,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel

    from fastapi_websocket_pubsub import Subscription

NOT_TOPICS = "'topics' must be a list of strings"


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


CALLS = [
    ("subscribe", {}),
    ("publish", {"data": 1}),
    ("publish", {"data": 1, "sync": False}),
]


@pytest.mark.parametrize(("method", "arguments"), CALLS)
@pytest.mark.parametrize(
    ("error", "code", "reason"),
    [
        (RpcRefusedError("the token does not allow this topic"), 1008, None),
        (RpcRefusedError("the topic moves, reconnect", code=1013), 1013, None),
        (PermissionError("secret-user may not read"), 1008, "the server refused these topics"),
    ],
)
async def test_a_restriction_closes_the_connection_with_its_reason(  # noqa: PLR0917
    app: "FastAPI",
    uri: str,
    method: str,
    arguments: dict[str, object],
    error: Exception,
    code: int,
    reason: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    events: list[object] = []
    checked: list[list[str]] = []

    async def observe(_subscription: "Subscription", data: object) -> None:
        events.append(data)

    async def check(topics: list[str], _channel: object) -> None:
        checked.append(topics)
        raise error

    await endpoint.subscribe("orders", observe)
    endpoint.notifier.add_channel_restriction(check)
    with caplog.at_level("DEBUG"):
        async with open_peer(uri) as peer:
            await peer.send(method, topics=["orders"], **arguments)
            assert await peer.closed() == (code, reason or str(error))
        await endpoint.publish("orders", "from the server")
    assert checked == [["orders"]]
    assert events == ["from the server"]
    assert "secret-user" not in caplog.text


async def test_a_refusal_leaves_other_peers_connected(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def check(topics: list[str], _channel: object) -> None:
        if "private" in topics:
            msg = "private topics are not for peers"
            raise RpcRefusedError(msg)

    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as allowed, open_peer(uri) as refused:
        assert await allowed.call("subscribe", topics=["orders"]) is True
        assert await refused.call("subscribe", topics=["orders"]) is True
        await refused.send("subscribe", topics=["orders", "private"])
        assert (await refused.closed())[0] == 1008
        await endpoint.publish(["orders"], 1)
        assert await allowed.event() == ("orders", 1)


async def test_a_failed_subscribe_hook_is_an_error_and_not_a_refusal(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def hook(_subscriber_id: str, _topics: list[str]) -> None:
        msg = "internal-detail"
        raise ValueError(msg)

    endpoint.notifier.register_subscribe_event(hook)
    async with open_peer(uri) as peer:
        await peer.send("subscribe", topics=["orders"])
        code, reason = await peer.closed()
    assert code == 1011
    assert "internal-detail" not in str(reason)


async def test_sync_decides_whether_a_publish_waits_for_server_callbacks(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    release = asyncio.Event()
    handled: list[object] = []

    async def slow(_subscription: "Subscription", data: object) -> None:
        await release.wait()
        handled.append(data)

    await endpoint.subscribe("orders", slow)
    async with open_peer(uri) as peer:
        assert await peer.call("publish", topics=["orders"], data=1, sync=False) is True
        assert handled == []
        waiting = asyncio.create_task(peer.call("publish", topics=["orders"], data=2))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        release.set()
        assert await waiting is True
        assert handled == [1, 2]


async def test_a_background_publication_finishes_after_its_publisher_left(
    app: "FastAPI", uri: str
) -> None:
    left = asyncio.Event()
    finished = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        left.set()

    endpoint = PubSubEndpoint(on_disconnect=[on_disconnect])
    endpoint.register_route(app)

    async def slow(_subscription: "Subscription", _data: object) -> None:
        await left.wait()
        # Nothing but the server's own reference keeps the task alive from here.
        gc.collect()
        await asyncio.sleep(0.05)
        finished.set()

    await endpoint.subscribe("orders", slow)
    async with open_peer(uri) as peer:
        assert await peer.call("publish", topics=["orders"], data=1, sync=False) is True
    async with asyncio.timeout(5):
        await finished.wait()


async def test_a_failed_background_publication_is_logged_by_type(
    app: "FastAPI", uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenNotifier(EventNotifier):
        @override
        async def notify(self, *_args: object, **_kwargs: object) -> None:
            msg = "internal-detail"
            raise ValueError(msg)

    PubSubEndpoint(notifier=BrokenNotifier()).register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("publish", topics=["orders"], data=1, sync=False) is True
        assert await peer.call("ping") == "pong"
    assert "Background publication failed (ValueError)" in caplog.text
    assert "internal-detail" not in caplog.text


async def test_subscriptions_end_with_their_channel(app: "FastAPI", uri: str) -> None:
    checking = asyncio.Event()
    release = asyncio.Event()
    channels: list[RpcChannel] = []

    async def on_connect(channel: "RpcChannel") -> None:
        channels.append(channel)

    async def check(_topics: list[str], _channel: object) -> None:
        checking.set()
        await release.wait()

    endpoint = PubSubEndpoint(on_connect=[on_connect])
    endpoint.register_route(app)
    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as peer:
        await peer.send("subscribe", topics=["orders"])
        async with asyncio.timeout(5):
            await checking.wait()
        closing = asyncio.create_task(channels[0].close())
        release.set()
        await closing
        await peer.closed()
    assert endpoint.notifier.topics_of(channels[0].id) == set()
