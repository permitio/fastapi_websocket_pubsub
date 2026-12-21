import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket
from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase, WebsocketRPCEndpoint

from fastapi_websocket_pubsub.event_broadcaster import EventBroadcaster
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import WebSocketRpcEventNotifier

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from fastapi_websocket_pubsub.event_notifier import (
        EventCallback,
        EventNotifier,
        Subscription,
        Topic,
        TopicList,
    )

ChannelCallback = Callable[[RpcChannel], Awaitable[None]]


class PubSubEndpoint:
    """Bridge FastAPI clients, local subscriptions and an optional external broadcaster.

    Args:
        methods_class: Optional subclass providing the PubSub RPC methods.
        notifier: Shared local event notifier.
        broadcaster: Broadcast service URL or an existing bridge to the same notifier.
        on_connect: Hooks to run when a channel connects.
        on_disconnect: Hooks to run when a channel closes.
        rpc_channel_get_remote_id: Request the peer's ID during RPC connection setup.
        ignore_broadcaster_disconnected: Keep local clients connected if the reader stops.
        endpoint: Preconfigured RPC endpoint with default methods or RpcEventServerMethods.
    """

    def __init__(
        self,
        methods_class: type[RpcEventServerMethods] | None = None,
        notifier: "EventNotifier | None" = None,
        broadcaster: EventBroadcaster | str | None = None,
        on_connect: list[ChannelCallback] | None = None,
        on_disconnect: list[ChannelCallback] | None = None,
        *,
        rpc_channel_get_remote_id: bool = False,
        ignore_broadcaster_disconnected: bool = True,
        endpoint: WebsocketRPCEndpoint | None = None,
    ) -> None:
        self.endpoint = endpoint or WebsocketRPCEndpoint(
            rpc_channel_get_remote_id=rpc_channel_get_remote_id
        )
        existing = self.endpoint.methods
        if isinstance(broadcaster, EventBroadcaster):
            if notifier is not None and notifier is not broadcaster.notifier:
                msg = "The broadcaster and endpoint must share a notifier"
                raise ValueError(msg)
            notifier = broadcaster.notifier
        if isinstance(existing, RpcEventServerMethods):
            if methods_class is not None:
                msg = "Cannot override methods_class on an already configured endpoint"
                raise ValueError(msg)
            if notifier is not None and notifier is not existing.event_notifier:
                msg = "The RPC methods and endpoint must share a notifier"
                raise ValueError(msg)
            self.methods = existing
        elif type(existing) is RpcMethodsBase:
            self.methods = (methods_class or RpcEventServerMethods)(
                notifier or WebSocketRpcEventNotifier()
            )
            self.endpoint.methods = self.methods
        else:
            msg = "The RPC endpoint must use default methods or RpcEventServerMethods"
            raise ValueError(msg)
        self.notifier = self.methods.event_notifier
        self.broadcaster = (
            EventBroadcaster(broadcaster, self.notifier)
            if isinstance(broadcaster, str)
            else broadcaster
        )
        # RPC 0.1.29 only exposes hook lists on the endpoint, with no public registration API.
        # Its annotations say Coroutine but RPC calls each item as a function.
        connects = self.endpoint._on_connect or []  # noqa: SLF001
        self.endpoint._on_connect = [  # noqa: SLF001  # ty: ignore[invalid-assignment]
            *connects,
            *(on_connect or []),
        ]
        self.endpoint._on_disconnect = [  # noqa: SLF001  # ty: ignore[invalid-assignment]
            self.on_disconnect,
            *(self.endpoint._on_disconnect or []),  # noqa: SLF001
            *(on_disconnect or []),
        ]
        self._id = self.notifier.gen_subscriber_id()
        self._subscriber_id = self.notifier.gen_subscriber_id()
        self._ignore_broadcaster_disconnected = ignore_broadcaster_disconnected

    async def subscribe(
        self, topics: "TopicList | Topic", callback: "EventCallback"
    ) -> "list[Subscription]":
        """Subscribe a local callback to published topics."""
        return await self.notifier.subscribe(self._subscriber_id, topics, callback)

    async def unsubscribe(self, topics: "TopicList | Topic") -> None:
        """Remove this server's local subscriptions to the selected topics."""
        await self.notifier.unsubscribe(self._subscriber_id, topics)

    async def publish(self, topics: "TopicList | Topic", data: object = None) -> None:
        """Deliver an event locally and share it with other servers when configured."""
        if self.broadcaster is None:
            await self.notifier.notify(topics, data, notifier_id=self._id)
        else:
            async with self.broadcaster.get_sharing_context():
                await self.notifier.notify(topics, data, notifier_id=self._id)

    notify = publish

    async def on_disconnect(self, channel: RpcChannel) -> None:
        """Release subscriptions owned by the disconnected client."""
        subscriber = channel.id
        if self.methods.use_remote_id:
            subscriber = await channel.get_other_channel_id() or subscriber
        await self.notifier.unsubscribe(subscriber)

    async def main_loop(
        self, websocket: WebSocket, client_id: str | None = None, **kwargs: Any
    ) -> None:
        """Serve one connection and pass its application context to RPC methods."""
        if client_id is not None:
            kwargs["client_id"] = client_id
        if self.broadcaster is None:
            await self.endpoint.main_loop(websocket, **kwargs)
            return
        async with self.broadcaster:
            reader = self.broadcaster.get_reader_task()
            if self._ignore_broadcaster_disconnected or reader is None:
                await self.endpoint.main_loop(websocket, **kwargs)
                return
            connection = asyncio.create_task(self.endpoint.main_loop(websocket, **kwargs))
            try:
                done, _ = await asyncio.wait(
                    [connection, reader], return_when=asyncio.FIRST_COMPLETED
                )
                if reader in done:
                    await reader
            finally:
                # Only this connection belongs to us. Other clients may share the reader.
                connection.cancel()
                with suppress(asyncio.CancelledError):
                    await connection

    def register_route(self, router: "FastAPI | APIRouter", path: str = "/pubsub") -> None:
        """Register a WebSocket route, including the broadcaster lifecycle when configured."""

        @router.websocket(path)
        async def websocket_endpoint(websocket: WebSocket) -> None:
            await self.main_loop(websocket)
