"""Server behavior as seen by a peer that speaks the wire format directly."""

import asyncio
import gc
import json
from functools import partial
from typing import TYPE_CHECKING

import pytest
from fastapi import WebSocket
from fastapi_websocket_rpc import (
    ConnectionManager,
    RpcMethodsBase,
    RpcRefusedError,
    WebsocketRPCEndpoint,
)
from typing_extensions import override
from websockets.asyncio.client import connect
from wire_peer import Peer, open_peer

from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    DeliveryLimits,
    EventBroadcaster,
    EventNotifier,
    PubSubEndpoint,
    RpcEventServerMethods,
    TopicLimits,
    WebSocketRpcEventNotifier,
    parse_topics,
)
from fastapi_websocket_pubsub.exceptions import CallbackCancelledError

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


@pytest.mark.parametrize("method", ["subscribe", "unsubscribe", "publish"])
async def test_a_topic_that_no_message_can_carry_is_refused(
    app: "FastAPI", uri: str, method: str
) -> None:
    endpoint = PubSubEndpoint(topic_limits=TopicLimits(max_topics=None, max_length=None))
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        await peer.send(method, topics=["orders", "\ud800"])
        assert await peer.closed() == (1008, "a topic must be valid Unicode text")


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


@pytest.mark.parametrize("sync", [True, False])
async def test_a_restriction_takes_topics_out_of_a_publication(
    app: "FastAPI", uri: str, *, sync: bool
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    published: asyncio.Queue[str] = asyncio.Queue()

    async def observe(subscription: "Subscription", _data: object) -> None:
        published.put_nowait(subscription.topic)

    async def drop_private(topics: list[str], _channel: object) -> None:
        topics.remove("private")

    await endpoint.subscribe(["private", "orders"], observe)
    endpoint.notifier.add_channel_restriction(drop_private)
    async with open_peer(uri) as peer, asyncio.timeout(5):
        assert await peer.call("publish", topics=["private", "orders"], sync=sync) is True
        assert await published.get() == "orders"
    assert published.empty()


async def test_a_peer_with_a_topic_and_all_topics_gets_each_event_once(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        for topic in (ALL_TOPICS, "orders"):
            assert await peer.call("subscribe", topics=[topic]) is True
        await endpoint.publish(["orders", "books"], 1)
        assert [await peer.event(), await peer.event()] == [("orders", 1), ("books", 1)]
        assert await peer.call("unsubscribe", topics=["orders"]) is True
        await endpoint.publish("orders", 2)
        assert await peer.event() == ("orders", 2)
        assert await peer.call("ping") == "pong"
        assert peer.events.empty()


@pytest.mark.parametrize("method", ["subscribe", "unsubscribe", "publish"])
@pytest.mark.parametrize(
    ("topics", "reason"),
    [
        (["a", "b", "c"], "a call may name at most 2 topics"),
        (["a", "12345"], "a topic may have at most 4 characters"),
        ("12345", "a topic may have at most 4 characters"),
    ],
)
async def test_a_call_past_a_topic_limit_is_refused(
    app: "FastAPI", uri: str, method: str, topics: object, reason: str
) -> None:
    endpoint = PubSubEndpoint(topic_limits=TopicLimits(max_topics=2, max_length=4))
    endpoint.register_route(app)
    checked: list[object] = []

    async def check(topics: list[str], _channel: object) -> None:
        checked.append(topics)

    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as peer:
        await peer.send(method, topics=topics)
        assert await peer.closed() == (1008, reason)
    assert checked == []


async def test_a_client_holds_topics_up_to_its_limit(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint(topic_limits=TopicLimits(max_topics=3))
    endpoint.register_route(app)

    async def check(_topics: list[str], _channel: object) -> None:
        # Calls that are checked at the same time must not pass the limit together.
        await asyncio.sleep(0.01)

    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as peer:
        assert await peer.call("subscribe", topics=["a", "b"]) is True
        assert await peer.call("subscribe", topics=["a", "b", "c"]) is True
        assert await peer.call("unsubscribe", topics=["a", "b"]) is True
        for topic in ("d", "e", "f"):
            await peer.send("subscribe", topics=[topic])
        assert await peer.closed() == (1008, "a client may subscribe to at most 3 topics")


async def test_each_connection_has_a_topic_limit_of_its_own(app: "FastAPI", uri: str) -> None:
    left = asyncio.Event()

    async def on_disconnect(_channel: object) -> None:
        left.set()

    endpoint = PubSubEndpoint(
        methods_class=partial(RpcEventServerMethods, rpc_channel_get_remote_id=True),
        notifier=WebSocketRpcEventNotifier(topic_limits=TopicLimits(max_topics=2)),
        on_disconnect=[on_disconnect],
        rpc_channel_get_remote_id=True,
    )
    endpoint.register_route(app)
    async with open_peer(uri, channel_id="shared") as first:
        async with open_peer(uri, channel_id="shared") as second:
            for peer in (first, second):
                assert await peer.call("subscribe", topics=["a", "b"]) is True
        await left.wait()
        assert await first.call("unsubscribe", topics=["a"]) is True
        assert await first.call("subscribe", topics=["c"]) is True
        await first.send("subscribe", topics=["d"])
        assert (await first.closed())[0] == 1008


@pytest.mark.parametrize(
    ("limits", "topics"),
    [
        (TopicLimits(max_topics=None, max_length=4), ["a", "b", "c"]),
        (TopicLimits(max_topics=2, max_length=None), ["a", "12345"]),
    ],
)
async def test_a_topic_limit_can_be_turned_off(
    app: "FastAPI", uri: str, limits: TopicLimits, topics: list[str]
) -> None:
    """test_a_call_past_a_topic_limit_is_refused makes the same calls with both limits."""
    PubSubEndpoint(topic_limits=limits).register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("subscribe", topics=topics) is True
        await peer.send("subscribe", topics=["a", "b", "12345"])
        assert (await peer.closed())[0] == 1008


async def test_code_of_the_server_has_no_topic_limits() -> None:
    endpoint = PubSubEndpoint(topic_limits=TopicLimits(max_topics=1, max_length=1))
    events: list[object] = []

    async def observe(_subscription: "Subscription", data: object) -> None:
        events.append(data)

    await endpoint.subscribe(["orders", "books"], observe)
    await endpoint.publish(["orders", "books"], 1)
    assert events == [1, 1]


@pytest.mark.parametrize("name", ["max_topics", "max_length"])
def test_a_topic_limit_must_be_positive(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        TopicLimits(**{name: 0})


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


async def test_a_publisher_waits_while_100_of_its_background_publications_run(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    release = asyncio.Event()
    all_finished = asyncio.Event()
    running: set[object] = set()
    finished: list[object] = []
    peak = 0

    async def slow(_subscription: "Subscription", data: object) -> None:
        nonlocal peak
        running.add(data)
        peak = max(peak, len(running))
        await release.wait()
        running.remove(data)
        finished.append(data)
        if len(finished) == 251:
            all_finished.set()

    await endpoint.subscribe("orders", slow)
    async with open_peer(uri) as busy, open_peer(uri) as other, asyncio.timeout(10):
        calls = [
            asyncio.create_task(busy.call("publish", topics=["orders"], data=number, sync=False))
            for number in range(250)
        ]
        await asyncio.gather(*calls[:100])
        assert await other.call("subscribe", topics=["books"]) is True
        assert await other.call("publish", topics=["orders"], data="other", sync=False) is True
        await endpoint.publish("books", 1)
        assert await other.event() == ("books", 1)
        assert running == {*range(100), "other"}
        assert not any(call.done() for call in calls[100:])

        release.set()
        assert await asyncio.gather(*calls) == [True] * 250
        await all_finished.wait()
        assert await busy.call("ping") == "pong"
    assert peak == 101
    assert sorted(finished, key=str) == sorted([*range(250), "other"], key=str)


async def test_a_publication_with_a_reply_waits_for_a_slot_too(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    release = asyncio.Event()
    started: list[object] = []

    async def slow(_subscription: "Subscription", data: object) -> None:
        started.append(data)
        await release.wait()

    await endpoint.subscribe("orders", slow)
    async with open_peer(uri) as peer, asyncio.timeout(10):
        for number in range(100):
            assert await peer.call("publish", topics=["orders"], data=number, sync=False) is True
        last = asyncio.create_task(peer.call("publish", topics=["orders"], data="last"))
        await asyncio.sleep(0.1)
        assert started == [*range(100)]
        release.set()
        assert await last is True
        assert started == [*range(100), "last"]


async def test_hooks_of_the_notifier_that_end_as_cancelled_raise_an_error(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def cancelled(_topics: object, _peer: object) -> None:
        raise asyncio.CancelledError

    endpoint.notifier.register_subscribe_event(cancelled)
    with pytest.raises(CallbackCancelledError):
        await endpoint.subscribe("orders", cancelled)
    endpoint.notifier.add_channel_restriction(cancelled)
    async with open_peer(uri) as peer:
        await peer.send("publish", topics=["orders"])
        assert await peer.closed() == (1008, "the server refused these topics")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("internal-detail"), "ValueError"),
        (asyncio.CancelledError("internal-detail"), "CallbackCancelledError"),
    ],
)
async def test_a_failed_background_publication_is_logged_by_type(
    app: "FastAPI", uri: str, caplog: pytest.LogCaptureFixture, error: BaseException, expected: str
) -> None:
    class BrokenNotifier(EventNotifier):
        @override
        async def notify(self, *_args: object, **_kwargs: object) -> None:
            raise error

    PubSubEndpoint(notifier=BrokenNotifier()).register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("publish", topics=["orders"], data=1, sync=False) is True
        assert await peer.call("ping") == "pong"
    assert f"Background publication failed ({expected})" in caplog.text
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


async def test_hooks_run_with_the_channel_and_why_it_closed(app: "FastAPI", uri: str) -> None:
    calls: asyncio.Queue[tuple[object, ...]] = asyncio.Queue()

    async def on_connect(channel: "RpcChannel") -> None:
        calls.put_nowait(("connect", channel.id))

    async def on_error(channel: "RpcChannel", error: Exception) -> None:
        calls.put_nowait(("error", channel.id, type(error)))

    async def on_disconnect(channel: "RpcChannel") -> None:
        calls.put_nowait(("disconnect", channel.id, channel.close_code, channel.close_reason))

    endpoint = PubSubEndpoint(
        on_connect=[on_connect], on_disconnect=[on_disconnect], on_error=[on_error]
    )
    endpoint.register_route(app)
    async with open_peer(uri) as peer, asyncio.timeout(5):
        kind, channel_id = await calls.get()
        assert kind == "connect"
        await peer.send("subscribe", topics=7)
        assert await calls.get() == ("error", channel_id, RpcRefusedError)
        assert await calls.get() == ("disconnect", channel_id, 1008, NOT_TOPICS)


async def test_on_connect_can_refuse_a_peer(app: "FastAPI", uri: str) -> None:
    async def on_connect(_channel: "RpcChannel") -> None:
        msg = "no more peers"
        raise RpcRefusedError(msg, code=1013)

    PubSubEndpoint(on_connect=[on_connect]).register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.closed() == (1013, "no more peers")


async def test_unsubscribe_ends_the_subscriptions_of_the_server() -> None:
    endpoint = PubSubEndpoint()
    received: list[str] = []

    async def receive(subscription: "Subscription", _data: object) -> None:
        received.append(subscription.topic)

    await endpoint.subscribe(["orders", "books"], receive)
    await endpoint.unsubscribe("orders")
    await endpoint.publish(["orders", "books"])
    assert received == ["books"]


async def test_the_client_id_of_a_route_is_in_the_context_of_the_channel(
    app: "FastAPI", uri: str
) -> None:
    contexts: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    async def on_connect(channel: "RpcChannel") -> None:
        await contexts.put(dict(channel.context))

    endpoint = PubSubEndpoint(on_connect=[on_connect])

    @app.websocket("/pubsub")
    async def route(websocket: WebSocket) -> None:
        await endpoint.main_loop(websocket, client_id="shop", region="eu")

    async with open_peer(uri):
        context = await contexts.get()
    assert (context["client_id"], context["region"]) == ("shop", "eu")


async def test_a_connection_manager_of_the_application_serves_the_endpoint(
    app: "FastAPI", uri: str
) -> None:
    class Manager(ConnectionManager):
        async def close_all(self) -> None:
            for websocket in self.active_connections.copy():
                await websocket.close(1012)

    ended = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        ended.set()

    manager = Manager()
    endpoint = PubSubEndpoint(connection_manager=manager, on_disconnect=[on_disconnect])
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("ping") == "pong"
        assert len(manager.active_connections) == 1
        await manager.close_all()
        assert (await peer.closed())[0] == 1012
    async with asyncio.timeout(5):
        await ended.wait()
    assert manager.active_connections == []


def test_one_thing_cannot_be_configured_twice() -> None:
    rpc = WebsocketRPCEndpoint()
    with pytest.raises(ValueError, match="connection_manager"):
        PubSubEndpoint(endpoint=rpc, connection_manager=ConnectionManager())
    with pytest.raises(ValueError, match="rpc_channel_get_remote_id"):
        PubSubEndpoint(endpoint=rpc, rpc_channel_get_remote_id=True)
    with pytest.raises(ValueError, match="delivery_limits"):
        PubSubEndpoint(notifier=EventNotifier(), delivery_limits=DeliveryLimits())
    with pytest.raises(ValueError, match="topic_limits"):
        PubSubEndpoint(notifier=EventNotifier(), topic_limits=TopicLimits())
    configured = WebsocketRPCEndpoint(RpcEventServerMethods(EventNotifier()))
    with pytest.raises(ValueError, match="delivery_limits"):
        PubSubEndpoint(endpoint=configured, delivery_limits=DeliveryLimits())


async def test_delivery_limits_reach_the_delivery(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint(delivery_limits=DeliveryLimits(max_pending=2))
    endpoint.register_route(app)
    # Without a reader this peer acknowledges nothing.
    async with connect(uri) as socket:
        await Peer(socket).send("subscribe", topics=["orders"])
        reply = json.loads(await socket.recv())
        assert reply["response"]["result"] is True
        for number in range(4):
            await endpoint.publish("orders", number)
        async with asyncio.timeout(5):
            await socket.wait_closed()


async def test_a_response_timeout_of_the_channel_does_not_apply_to_events(
    app: "FastAPI", uri: str
) -> None:
    channels: list[RpcChannel] = []

    async def on_connect(channel: "RpcChannel") -> None:
        channel.default_response_timeout = 0.05
        channels.append(channel)

    notifier = WebSocketRpcEventNotifier()
    endpoint = PubSubEndpoint(notifier=notifier, on_connect=[on_connect])
    endpoint.register_route(app)
    # Without a reader this peer acknowledges nothing.
    async with connect(uri) as socket, asyncio.timeout(5):
        await Peer(socket).send("subscribe", topics=["orders"])
        await socket.recv()
        await endpoint.publish("orders", 1)
        await socket.recv()
        await asyncio.sleep(0.2)
        assert notifier.pending(channels[0]).messages == 1


class LimitedMethods(RpcEventServerMethods):
    """Refuse calls naming too many topics."""

    def __init__(self, event_notifier: EventNotifier, *, max_topics: int) -> None:
        super().__init__(event_notifier)
        self.max_topics = max_topics

    @override
    async def subscribe(self, topics: list[str] | str | None = None) -> bool:
        names = parse_topics(topics)
        if len(names) > self.max_topics:
            msg = f"a call may name {self.max_topics} topics"
            raise RpcRefusedError(msg)
        return await super().subscribe(names)


async def test_methods_may_come_from_a_partial(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint(methods_class=partial(LimitedMethods, max_topics=2))
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("subscribe", topics=["orders", "books", "books"]) is True
        await endpoint.publish("books", 1)
        assert await peer.event() == ("books", 1)
        await peer.send("subscribe", topics=["orders", "books", "music"])
        assert await peer.closed() == (1008, "a call may name 2 topics")


def test_a_factory_must_use_the_notifier_it_is_given() -> None:
    def own_notifier(_: EventNotifier) -> RpcEventServerMethods:
        return RpcEventServerMethods(WebSocketRpcEventNotifier())

    bridge = EventBroadcaster("memory://", EventNotifier())
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(methods_class=own_notifier, broadcaster=bridge)
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(methods_class=own_notifier, notifier=EventNotifier())
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(methods_class=own_notifier, delivery_limits=DeliveryLimits())
    endpoint = PubSubEndpoint(methods_class=own_notifier)
    assert endpoint.notifier is endpoint.methods.event_notifier


def test_a_factory_must_return_server_methods() -> None:
    with pytest.raises(TypeError, match="RpcEventServerMethods"):
        PubSubEndpoint(methods_class=lambda _: RpcMethodsBase())  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("reports_id", [False, True])
async def test_a_peer_is_unsubscribed_whether_or_not_its_remote_id_arrived(
    app: "FastAPI", uri: str, *, reports_id: bool
) -> None:
    released: asyncio.Queue[str] = asyncio.Queue()
    held: list[tuple[str, list[str]]] = []

    async def on_subscribe(subscriber_id: str, topics: list[str]) -> None:
        held.append((subscriber_id, topics))

    async def on_unsubscribe(subscriber_id: str, _topics: list[str]) -> None:
        released.put_nowait(subscriber_id)

    endpoint = PubSubEndpoint(
        methods_class=partial(RpcEventServerMethods, rpc_channel_get_remote_id=True),
        rpc_channel_get_remote_id=True,
    )
    endpoint.register_route(app)
    endpoint.notifier.register_subscribe_event(on_subscribe)
    endpoint.notifier.register_unsubscribe_event(on_unsubscribe)
    async with open_peer(uri, channel_id="reported" if reports_id else None) as peer:
        if reports_id:
            assert await peer.call("subscribe", topics=["orders"]) is True
        else:
            await peer.send("subscribe", topics=["orders"])
            await asyncio.sleep(0.05)
    async with asyncio.timeout(5):
        subscriber_id = await released.get()
    assert held == ([("reported", ["orders"])] if reports_id else [])
    assert (subscriber_id == "reported") is reports_id
    assert not endpoint.notifier.topics_of("reported")


async def test_a_peer_with_a_remote_id_does_not_get_its_own_events(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint(
        methods_class=partial(RpcEventServerMethods, rpc_channel_get_remote_id=True),
        rpc_channel_get_remote_id=True,
    )
    endpoint.register_route(app)
    async with open_peer(uri, channel_id="reported") as peer:
        assert await peer.call("subscribe", topics=["orders"]) is True
        assert await peer.call("publish", topics=["orders"], data="own") is True
        await endpoint.publish("orders", "other")
        assert await peer.event() == ("orders", "other")


async def test_unsubscribe_ends_only_the_subscriptions_of_its_connection(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint(
        methods_class=partial(RpcEventServerMethods, rpc_channel_get_remote_id=True),
        rpc_channel_get_remote_id=True,
    )
    endpoint.register_route(app)
    async with open_peer(uri, channel_id="same") as first, open_peer(uri, "same") as second:
        for peer in (first, second):
            assert await peer.call("subscribe", topics=["orders", "books"]) is True
        assert await second.call("unsubscribe", topics=["orders"]) is True
        await endpoint.publish(["orders", "books"], 1)
        assert [await first.event(), await first.event()] == [("orders", 1), ("books", 1)]
        assert await second.event() == ("books", 1)
        assert await second.call("ping") == "pong"
        assert second.events.empty()


async def test_a_publication_finishes_when_its_publisher_leaves_before_the_reply(
    app: "FastAPI", uri: str
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    entered = asyncio.Event()
    left = asyncio.Event()
    finished = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        left.set()

    async def slow(_subscription: "Subscription", _data: object) -> None:
        entered.set()
        await left.wait()
        await asyncio.sleep(0.02)
        finished.set()

    endpoint.endpoint.register_disconnect_handler([on_disconnect])
    await endpoint.subscribe("orders", slow)
    async with asyncio.timeout(5):
        async with open_peer(uri) as peer:
            await peer.send("publish", topics=["orders"], data=1)
            await entered.wait()
        await finished.wait()


async def test_a_publication_that_fails_after_its_publisher_left_is_logged(
    app: "FastAPI", uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    entered = asyncio.Event()
    left = asyncio.Event()

    class Failing(WebSocketRpcEventNotifier):
        @override
        async def notify(self, *_args: object, **_kwargs: object) -> None:
            entered.set()
            await left.wait()
            msg = "internal-detail"
            raise ValueError(msg)

    async def on_disconnect(_channel: "RpcChannel") -> None:
        left.set()

    endpoint = PubSubEndpoint(notifier=Failing(), on_disconnect=[on_disconnect])
    endpoint.register_route(app)
    async with asyncio.timeout(5):
        async with open_peer(uri) as peer:
            await peer.send("publish", topics=["orders"], data=1)
            await entered.wait()
        while "failed (ValueError" not in caplog.text:  # noqa: ASYNC110 - a log sets no event.
            await asyncio.sleep(0.01)
    assert "internal-detail" not in caplog.text
