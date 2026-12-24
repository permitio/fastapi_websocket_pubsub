"""A server with its own policy, built only from public names of the libraries.

It limits what clients may use, freezes publications while the servers cannot reach each other,
and makes its clients connect again after that, so that they fetch the state they missed.
"""

import asyncio
from typing import TYPE_CHECKING

from fastapi_websocket_rpc import ConnectionManager, RpcRefusedError
from typing_extensions import override

from fastapi_websocket_pubsub import (
    DeliveryLimits,
    EventBroadcaster,
    PubSubEndpoint,
    RpcEventServerMethods,
    Subscription,
    Topic,
    TopicList,
    WebSocketRpcEventNotifier,
    parse_topics,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import WebSocket
    from fastapi_websocket_rpc import RpcChannel

SERVICE_RESTART = 1012


class Connections(ConnectionManager):
    """Track the clients and close them all on request."""

    async def close_all(self) -> None:
        """Ask every client to connect again."""
        for websocket in self.active_connections.copy():
            await websocket.close(SERVICE_RESTART)


class Notifier(WebSocketRpcEventNotifier):
    """Count deliveries and know how many topics a client would hold."""

    def __init__(self, limits: DeliveryLimits) -> None:
        super().__init__(limits)
        self.delivered = 0

    def count_with(self, subscriber_id: str, topics: TopicList) -> int:
        """Count the topics held after subscribing to more."""
        return len(self.topics_of(subscriber_id).union(topics))

    @override
    async def deliver(self, subscription: Subscription, data: object) -> None:
        await super().deliver(subscription, data)
        self.delivered += 1


class Methods(RpcEventServerMethods):
    """Limit what one client may subscribe to and publish.

    Publications of clients do not go through `CustomServer.publish`, so they freeze here.
    """

    def __init__(
        self, notifier: Notifier, *, max_topics: int, is_frozen: "Callable[[], bool]"
    ) -> None:
        super().__init__(notifier)
        self.notifier = notifier
        self.max_topics = max_topics
        self.is_frozen = is_frozen

    @override
    async def subscribe(self, topics: TopicList | Topic | None = None) -> bool:
        names = parse_topics(topics, self.notifier.topic_limits)
        if self.notifier.count_with(self.subscriber_id, names) > self.max_topics:
            msg = f"a client may hold {self.max_topics} topics"
            raise RpcRefusedError(msg)
        return await super().subscribe(names)

    @override
    async def publish(
        self,
        topics: TopicList | Topic | None = None,
        data: object = None,
        *,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> bool:
        names = parse_topics(topics, self.notifier.topic_limits)
        if self.channel.context["role"] != "source":
            msg = "the token does not allow publishing"
            raise RpcRefusedError(msg)
        if self.is_frozen():
            return False
        return await super().publish(names, data, sync=sync, notifier_id=notifier_id)


class CustomServer(PubSubEndpoint):
    """Serve clients by the rules above.

    Args:
        make_bridge: Creates the broadcaster on the notifier of this server.
        max_topics: Topics one client may hold.
    """

    def __init__(
        self, make_bridge: "Callable[[Notifier], EventBroadcaster]", *, max_topics: int = 2
    ) -> None:
        self.connections = Connections()
        self.peer_notifier = Notifier(DeliveryLimits(max_pending=100))
        self.peer_notifier.add_channel_restriction(self.check_topics)
        self.bridge = make_bridge(self.peer_notifier)
        self.bridge.on_disconnect(self.freeze)
        self.bridge.on_reconnect(self.resync)
        self.bridge.on_give_up(self.unfreeze)
        self.resync_due = False
        self.frozen = 0
        self.closed: asyncio.Queue[tuple[int | None, str | None]] = asyncio.Queue()
        super().__init__(
            methods_class=lambda _: Methods(
                self.peer_notifier, max_topics=max_topics, is_frozen=self.is_frozen
            ),
            notifier=self.peer_notifier,
            broadcaster=self.bridge,
            on_disconnect=[self.note_closed],
            connection_manager=self.connections,
            ignore_broadcaster_disconnected=False,
        )

    def is_frozen(self) -> bool:
        """Tell whether publications are dropped, whoever sends them."""
        # The gap ends before the clients were told, and starts before the hook ran.
        return self.resync_due or self.bridge.in_gap

    async def freeze(self) -> None:
        """Hold publications until the clients were told to fetch what they missed."""
        self.resync_due = True

    async def unfreeze(self) -> None:
        """Publish again."""
        self.resync_due = False

    async def resync(self) -> None:
        """Make every client connect again, then publish again."""
        await self.connections.close_all()
        await self.unfreeze()

    async def note_closed(self, channel: "RpcChannel") -> None:
        """Record why a client's connection ended."""
        await self.closed.put((channel.close_code, channel.close_reason))

    async def check_topics(self, topics: TopicList, channel: "RpcChannel") -> None:
        """Refuse topics of other tenants."""
        tenant = channel.context["tenant"]
        if any(not topic.startswith(f"{tenant}:") for topic in topics):
            msg = "a topic belongs to another tenant"
            raise RpcRefusedError(msg)

    @override
    async def publish(self, topics: TopicList | Topic, data: object = None) -> None:
        if self.is_frozen():
            self.frozen += 1
            return
        await super().publish(topics, data)

    async def serve(self, websocket: "WebSocket", tenant: str, role: str) -> None:
        """Serve a client whose credentials the application verified."""
        await self.main_loop(websocket, tenant=tenant, role=role)
