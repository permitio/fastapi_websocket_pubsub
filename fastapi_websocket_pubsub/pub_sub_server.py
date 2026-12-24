import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket, WebSocketDisconnect
from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase, WebsocketRPCEndpoint

from fastapi_websocket_pubsub.event_broadcaster import EventBroadcaster
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    CLOSE_TIMEOUT,
    TRY_AGAIN_LATER,
    WebSocketRpcEventNotifier,
)

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI
    from fastapi_websocket_rpc import ConnectionManager

    from fastapi_websocket_pubsub.event_notifier import (
        EventCallback,
        EventNotifier,
        Subscription,
        Topic,
        TopicLimits,
        TopicList,
    )
    from fastapi_websocket_pubsub.websocket_rpc_event_notifier import DeliveryLimits

ChannelCallback = Callable[[RpcChannel], Awaitable[object]]
ChannelErrorCallback = Callable[[RpcChannel, Exception], Awaitable[object]]


class PubSubEndpoint:
    """Bridge FastAPI clients, local subscriptions and an optional external broadcaster.

    Args:
        methods_class: Subclass of RpcEventServerMethods, or any callable that takes the notifier
            and returns such methods, for example a functools.partial.
        notifier: Shared local event notifier.
        broadcaster: Broadcast service URL or an existing bridge to the same notifier.
        on_connect: Hooks to run when a channel connects. One that raises RpcRefusedError closes
            the connection with its reason.
        on_disconnect: Hooks to run when a channel closes. The channel's close_code and
            close_reason say why.
        on_error: Hooks to run with the channel and the exception when a request fails.
        connection_manager: Accepts and tracks the WebSocket connections.
        delivery_limits: What a slow peer may leave unacknowledged. Configure the limits on the
            notifier instead when passing one.
        topic_limits: How many topics a client may hold and name, and how long they may be.
            Configure the limits on the notifier instead when passing one.
        rpc_channel_get_remote_id: Request the peer's ID during RPC connection setup. The methods
            have an option of the same name.
        ignore_broadcaster_disconnected: Keep local clients connected if the reader stops. When
            False, they are closed with status 1013.
        endpoint: Preconfigured RPC endpoint with default methods or RpcEventServerMethods.

    Raises:
        ValueError: Two arguments configure the same thing differently.
        TypeError: methods_class returned something other than RpcEventServerMethods.
    """

    def __init__(
        self,
        methods_class: "Callable[[EventNotifier], RpcEventServerMethods] | None" = None,
        notifier: "EventNotifier | None" = None,
        broadcaster: EventBroadcaster | str | None = None,
        on_connect: Iterable[ChannelCallback] | None = None,
        on_disconnect: Iterable[ChannelCallback] | None = None,
        *,
        on_error: Iterable[ChannelErrorCallback] | None = None,
        connection_manager: "ConnectionManager | None" = None,
        delivery_limits: "DeliveryLimits | None" = None,
        topic_limits: "TopicLimits | None" = None,
        rpc_channel_get_remote_id: bool = False,
        ignore_broadcaster_disconnected: bool = True,
        endpoint: WebsocketRPCEndpoint | None = None,
    ) -> None:
        if endpoint is not None and connection_manager is not None:
            msg = "Cannot override connection_manager on an already configured endpoint"
            raise ValueError(msg)
        if endpoint is not None and rpc_channel_get_remote_id:
            msg = "Set rpc_channel_get_remote_id on the endpoint that is already configured"
            raise ValueError(msg)
        self.endpoint = endpoint or WebsocketRPCEndpoint(
            manager=connection_manager, rpc_channel_get_remote_id=rpc_channel_get_remote_id
        )
        if isinstance(broadcaster, EventBroadcaster):
            if notifier is not None and notifier is not broadcaster.notifier:
                msg = "The broadcaster and endpoint must share a notifier"
                raise ValueError(msg)
            notifier = broadcaster.notifier
        if delivery_limits is not None or topic_limits is not None:
            if notifier is not None or isinstance(self.endpoint.methods, RpcEventServerMethods):
                name = "delivery_limits" if delivery_limits is not None else "topic_limits"
                msg = f"Set {name} on the notifier that is already configured"
                raise ValueError(msg)
            notifier = WebSocketRpcEventNotifier(delivery_limits, topic_limits=topic_limits)
        self.methods = self._configure_methods(methods_class, notifier)
        self.notifier = self.methods.event_notifier
        self.broadcaster = (
            EventBroadcaster(broadcaster, self.notifier)
            if isinstance(broadcaster, str)
            else broadcaster
        )
        self.endpoint.register_connect_handler(on_connect or ())
        self.endpoint.register_disconnect_handler([self.on_disconnect, *(on_disconnect or ())])
        self.endpoint.register_error_handler(on_error or ())
        self._id = self.notifier.gen_subscriber_id()
        self._subscriber_id = self.notifier.gen_subscriber_id()
        self._ignore_broadcaster_disconnected = ignore_broadcaster_disconnected

    def _configure_methods(
        self,
        methods_class: "Callable[[EventNotifier], RpcEventServerMethods] | None",
        notifier: "EventNotifier | None",
    ) -> RpcEventServerMethods:
        """Get the methods that the RPC endpoint has, or give it new ones."""
        methods = self.endpoint.methods
        if type(methods) is RpcMethodsBase:
            methods = (methods_class or RpcEventServerMethods)(
                notifier if notifier is not None else WebSocketRpcEventNotifier()
            )
            if not isinstance(methods, RpcEventServerMethods):
                msg = "methods_class must return RpcEventServerMethods"
                raise TypeError(msg)
            self.endpoint.methods = methods
        elif not isinstance(methods, RpcEventServerMethods):
            msg = "The RPC endpoint must use default methods or RpcEventServerMethods"
            raise ValueError(msg)
        elif methods_class is not None:
            msg = "Cannot override methods_class on an already configured endpoint"
            raise ValueError(msg)
        if notifier is not None and notifier is not methods.event_notifier:
            msg = "The RPC methods and endpoint must share a notifier"
            raise ValueError(msg)
        return methods

    async def subscribe(
        self, topics: "TopicList | Topic", callback: "EventCallback"
    ) -> "list[Subscription]":
        """Subscribe a local callback to published topics."""
        return await self.notifier.subscribe(self._subscriber_id, topics, callback)

    async def unsubscribe(self, topics: "TopicList | Topic") -> None:
        """Remove this server's local subscriptions to the selected topics."""
        await self.notifier.unsubscribe(self._subscriber_id, topics)

    async def publish(self, topics: "TopicList | Topic", data: object = None) -> None:
        """Deliver an event locally and share it with other servers when configured.

        Publications of clients do not come through here. Their RPC methods hand them to the
        notifier, so an override that drops or changes events does not see them. Override
        `publish` of the methods class too.
        """
        if self.broadcaster is None:
            await self.notifier.notify(topics, data, notifier_id=self._id)
        else:
            async with self.broadcaster.get_sharing_context():
                await self.notifier.notify(topics, data, notifier_id=self._id)

    async def notify(self, topics: "TopicList | Topic", data: object = None) -> None:
        """Publish an event. A subclass that overrides publish changes this method too."""
        await self.publish(topics, data)

    async def on_disconnect(self, channel: RpcChannel) -> None:
        """Release subscriptions owned by the disconnected client."""
        # Asking the channel for its remote ID here could wait for a peer that is gone.
        methods = channel.methods
        served = isinstance(methods, RpcEventServerMethods)
        await self.notifier.forget(methods.subscriber_id if served else channel.id, channel)

    async def main_loop(
        self, websocket: WebSocket, client_id: str | None = None, **kwargs: Any
    ) -> None:
        """Serve one connection and pass its application context to RPC methods.

        Cancelling it sends no close frame. Call `websocket.close(code, reason)` afterwards, or the
        peer sees a lost connection.
        """
        if client_id is not None:
            kwargs["client_id"] = client_id
        if self.broadcaster is None:
            await self.endpoint.main_loop(websocket, **kwargs)
            return
        async with self.broadcaster:
            # A publish-only bridge may have a reader that belongs to another listener.
            only_publishes = self.broadcaster.is_publish_only
            reader = None if only_publishes else self.broadcaster.get_reader_task()
            if self._ignore_broadcaster_disconnected or reader is None:
                await self.endpoint.main_loop(websocket, **kwargs)
                return
            connection = asyncio.create_task(self.endpoint.main_loop(websocket, **kwargs))
            try:
                await asyncio.wait([connection, reader], return_when=asyncio.FIRST_COMPLETED)
                if not connection.done():
                    # The peer may have left at the same moment. One that stopped reading can also
                    # block the close frame.
                    with suppress(RuntimeError, WebSocketDisconnect, TimeoutError):
                        async with asyncio.timeout(CLOSE_TIMEOUT):
                            await websocket.close(
                                TRY_AGAIN_LATER, "the server lost its broadcaster"
                            )
            finally:
                # Only this connection belongs to us. Other clients may share the reader.
                connection.cancel()
                try:
                    await connection
                except asyncio.CancelledError:
                    # Raised for the connection, or because this task was cancelled meanwhile.
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise

    def register_route(self, router: "FastAPI | APIRouter", path: str = "/pubsub") -> None:
        """Register a WebSocket route, including the broadcaster lifecycle when configured."""

        @router.websocket(path)
        async def websocket_endpoint(websocket: WebSocket) -> None:
            await self.main_loop(websocket)
