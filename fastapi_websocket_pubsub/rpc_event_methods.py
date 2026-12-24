# Peers receive the names of these return types, so this module must not postpone annotations.
import asyncio
from typing import TYPE_CHECKING

from fastapi_websocket_rpc import RpcMethodsBase, RpcRefusedError
from typing_extensions import override

from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_pubsub.logger import describe_error, get_logger

if TYPE_CHECKING:
    from fastapi_websocket_rpc import RpcChannel

    from fastapi_websocket_pubsub.event_notifier import (
        EventNotifier,
        Subscription,
        Topic,
        TopicList,
    )
    from fastapi_websocket_pubsub.pub_sub_client import PubSubClient

# Publications with sync=False that one peer may have running at once.
MAX_BACKGROUND_PUBLICATIONS = 100


def parse_topics(topics: object) -> "TopicList":
    """Return the topics a peer sent, each once, in the order given.

    RPC passes arguments as the peer sent them. A subclass that overrides a method reads its
    topics through this function before using them.

    Args:
        topics: A list of topics, one topic, or None for no topics.

    Raises:
        RpcRefusedError: The value is anything else.
    """
    if topics is None:
        return []
    if isinstance(topics, str):
        return [topics]
    if isinstance(topics, list) and all(isinstance(topic, str) for topic in topics):
        return list(dict.fromkeys(topics))
    msg = "'topics' must be a list of strings"
    raise RpcRefusedError(msg)


class RpcEventServerMethods(RpcMethodsBase):
    """Expose event operations on the RPC channel bound to one connected client.

    A refused call raises RpcRefusedError, which closes the connection and gives the peer the
    reason. Subclasses may refuse calls the same way. A public method of a subclass is callable
    by peers.

    Args:
        event_notifier: Notifier holding the subscriptions of every peer.
        rpc_channel_get_remote_id: Identify each peer by the channel ID it reports. The RPC
            endpoint must request that ID too.
    """

    def __init__(
        self, event_notifier: "EventNotifier", *, rpc_channel_get_remote_id: bool = False
    ) -> None:
        super().__init__()
        self.event_notifier = event_notifier
        self.use_remote_id = rpc_channel_get_remote_id
        self._remote_id: str | None = None
        # The copy of these methods for each connection shares this set, so a publication
        # outlives the connection of its publisher.
        self._publications: set[asyncio.Task[None]] = set()
        self._publication_slots = asyncio.Semaphore(MAX_BACKGROUND_PUBLICATIONS)

    @override
    def _set_channel_(self, channel: "RpcChannel") -> None:
        super()._set_channel_(channel)
        # Unlike the set above, each connection has its own.
        self._publication_slots = asyncio.Semaphore(MAX_BACKGROUND_PUBLICATIONS)

    @property
    def subscriber_id(self) -> str:
        """The ID holding this peer's subscriptions, its own channel's until a remote ID came."""
        return self._remote_id or str(self.channel.id)

    async def _resolve_subscriber_id(self) -> str:
        if self.use_remote_id and self._remote_id is None:
            self._remote_id = await self.channel.get_other_channel_id()
        return self.subscriber_id

    async def subscribe(self, topics: "TopicList | Topic | None" = None) -> bool:
        """Check permissions and forward notifications to the subscribing peer.

        Raises:
            RpcRefusedError: The topics are malformed or a channel restriction refused them.
        """

        async def callback(subscription: "Subscription", data: object) -> None:
            payload = subscription.model_dump(exclude={"callback"})
            arguments = {"subscription": payload, "data": data}
            # The notifier limits how long a peer may take.
            await self.channel.call("notify", arguments, timeout=None)

        names = parse_topics(topics)
        subscriber_id = await self._resolve_subscriber_id()
        await self.event_notifier.subscribe(subscriber_id, names, callback, self.channel)
        return True

    async def unsubscribe(self, topics: "TopicList | Topic | None" = None) -> bool:
        """Unsubscribe the calling channel.

        Raises:
            RpcRefusedError: The topics are malformed.
        """
        names = parse_topics(topics)
        subscriber_id = await self._resolve_subscriber_id()
        await self.event_notifier.unsubscribe(subscriber_id, names, self.channel)
        return True

    async def publish(
        self,
        topics: "TopicList | Topic | None" = None,
        data: object = None,
        *,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> bool:
        """Check permissions, then publish to the other subscribers.

        Args:
            topics: Topics to publish on.
            data: Event data, passed to every subscriber.
            sync: Reply once the event is handed to the delivery of each subscribed peer and
                the callbacks of this server have run. No reply means that a peer received the
                event. When False, reply after the checks and publish in the background. While
                100 of those run for this peer, the reply and its next calls wait for one to end.
                A publication that started finishes even if this peer disconnects.
            notifier_id: Sender to exclude from delivery instead of this peer.

        Raises:
            RpcRefusedError: The topics are malformed or a channel restriction refused them.
        """
        names = parse_topics(topics)
        sender = notifier_id if notifier_id is not None else await self._resolve_subscriber_id()
        if sync:
            task = self._start_publication(names, data, sender, self.channel)
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                # The peer left, so nobody else gets the error.
                task.add_done_callback(self._log_failure)
                raise
            task.result()
            return True
        await self.event_notifier.restrict(names, self.channel)
        await self._publication_slots.acquire()
        task = self._start_publication(names, data, sender)
        task.add_done_callback(self._background_publication_done)
        return True

    def _start_publication(self, *args: object) -> "asyncio.Task[None]":
        task = asyncio.create_task(run_callback(self.event_notifier.notify, *args))
        self._publications.add(task)
        task.add_done_callback(self._publications.discard)
        return task

    def _background_publication_done(self, task: "asyncio.Task[None]") -> None:
        self._publication_slots.release()
        self._log_failure(task)

    def _log_failure(self, task: "asyncio.Task[None]") -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            get_logger("PubSubServer").error(
                f"Background publication failed {describe_error(error, self.event_notifier.notify)}"
            )

    async def ping(self) -> str:
        """Confirm this client can reach the event service."""
        return "pong"


class RpcEventClientMethods(RpcMethodsBase):
    """Expose the notification callback to a remote PubSub server."""

    def __init__(self, client: "PubSubClient") -> None:
        super().__init__()
        self.client = client

    # Released servers receive "None" as "str", which an annotation would change.
    async def notify(self, subscription: dict[str, str], data: object = None):  # noqa: ANN201
        """Dispatch an incoming notification to local callbacks."""
        await self.client.trigger_topic(topic=subscription["topic"], data=data)
