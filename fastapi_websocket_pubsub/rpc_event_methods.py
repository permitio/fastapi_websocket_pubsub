import asyncio
from typing import TYPE_CHECKING

from fastapi_websocket_rpc import RpcMethodsBase

from fastapi_websocket_pubsub.logger import get_logger

if TYPE_CHECKING:
    from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription
    from fastapi_websocket_pubsub.pub_sub_client import PubSubClient

logger = get_logger("PubSubServer")


class RpcEventServerMethods(RpcMethodsBase):
    """Expose event operations on the RPC channel bound to one connected client."""

    def __init__(
        self, event_notifier: "EventNotifier", *, rpc_channel_get_remote_id: bool = False
    ) -> None:
        super().__init__()
        self.event_notifier = event_notifier
        self.use_remote_id = rpc_channel_get_remote_id
        self._publications: set[asyncio.Task[bool]] = set()

    async def _subscriber_id(self) -> str:
        if self.use_remote_id:
            remote_id = await self.channel.get_other_channel_id()
            if remote_id:
                return str(remote_id)
        return str(self.channel.id)

    async def subscribe(self, topics: list[str] | None = None) -> bool:
        """Check permissions and forward notifications to the subscribing peer."""

        async def callback(subscription: "Subscription", data: object) -> None:
            payload = subscription.model_dump(exclude={"callback"})
            await self.channel.call("notify", {"subscription": payload, "data": data})

        try:
            await self.event_notifier.subscribe(
                await self._subscriber_id(), topics or [], callback, self.channel
            )
        except Exception as exc:  # noqa: BLE001 - application permission checks may raise.
            logger.warning("Subscription rejected (%s)", type(exc).__name__)
            return False
        return True

    async def unsubscribe(self, topics: list[str] | None = None) -> bool:
        """Unsubscribe only the calling channel, including when it uses a remote ID."""
        await self.event_notifier.unsubscribe(await self._subscriber_id(), topics or [])
        return True

    async def publish(
        self,
        topics: list[str] | None = None,
        data: object = None,
        *,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> bool:
        """Publish now or schedule delivery without blocking the client's RPC reader."""
        if not sync:
            task = asyncio.create_task(self.publish(topics, data, notifier_id=notifier_id))
            self._publications.add(task)
            task.add_done_callback(self._publications.discard)
            return True
        try:
            sender = notifier_id if notifier_id is not None else await self._subscriber_id()
            await self.event_notifier.notify(topics or [], data, sender, self.channel)
        except Exception as exc:  # noqa: BLE001 - application permission checks may raise.
            logger.warning("Publication rejected (%s)", type(exc).__name__)
            return False
        return True

    async def ping(self) -> str:
        """Confirm this client can reach the event service."""
        return "pong"


class RpcEventClientMethods(RpcMethodsBase):
    """Expose the notification callback to a remote PubSub server."""

    def __init__(self, client: "PubSubClient") -> None:
        super().__init__()
        self.client = client

    async def notify(self, subscription: dict[str, str], data: object = None) -> None:
        """Dispatch an incoming notification to local callbacks."""
        await self.client.trigger_topic(topic=subscription["topic"], data=data)
