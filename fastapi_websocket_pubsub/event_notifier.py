import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi_websocket_rpc import RpcChannel
from fastapi_websocket_rpc.utils import gen_uid
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from fastapi_websocket_pubsub.logger import get_logger

logger = get_logger("EventNotifier")

ALL_TOPICS = "__EventNotifier_ALL_TOPICS__"
SubscriberId = str
SubscriptionId = str
Topic = str
TopicList = list[Topic]
EventCallback = Callable[["Subscription", object], Awaitable[None]]
SubscriptionCallback = Callable[[SubscriberId, TopicList], Awaitable[None]]
ChannelRestriction = Callable[[TopicList, RpcChannel], Awaitable[None]]


class Subscription(BaseModel):
    """One subscriber's callback for a topic, identified independently of the subscriber.

    `channel` is the connection of the peer that subscribed, or None for a callback of this
    server. It is never part of a dump, so it never reaches a peer.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: SubscriptionId
    subscriber_id: SubscriberId
    topic: Topic
    callback: EventCallback | None = None
    notifier_id: str | None = None
    channel: Annotated[RpcChannel | None, SkipValidation] = Field(
        default=None, exclude=True, repr=False
    )


Subscribers = dict[SubscriberId, list[Subscription]]


class EventNotifier:
    """Maintain local topic subscriptions and dispatch events on the current event loop."""

    def __init__(self) -> None:
        self._topics: dict[Topic, Subscribers] = {}
        self._topics_held: dict[SubscriberId, dict[Topic, None]] = {}
        self._on_subscribe_events: list[SubscriptionCallback] = []
        self._on_unsubscribe_events: list[SubscriptionCallback] = []
        self._channel_restrictions: list[ChannelRestriction] = []

    def gen_subscriber_id(self) -> SubscriberId:
        """Generate a subscriber ID."""
        return str(gen_uid())

    def gen_subscription_id(self) -> SubscriptionId:
        """Generate an ID for one topic subscription."""
        return str(gen_uid())

    def add_channel_restriction(self, restriction_callback: ChannelRestriction) -> None:
        """Register a check that can deny a subscription or publication by raising."""
        self._channel_restrictions.append(restriction_callback)

    async def subscribe(
        self,
        subscriber_id: SubscriberId,
        topics: TopicList | Topic,
        callback: EventCallback,
        channel: RpcChannel | None = None,
    ) -> list[Subscription]:
        """Register one callback per topic after all channel restrictions pass.

        Each topic counts once: a topic the subscriber holds already with the same callback,
        or for the same channel, keeps its subscription and gets no other. A subscriber may
        hold a topic with several callbacks of this server.

        Args:
            subscriber_id: Identity to use for unsubscribe and self-delivery checks.
            topics: A topic, a list of topics, or ALL_TOPICS for every current and future topic.
            callback: Async function called with the subscription and event data.
            channel: RPC channel to check when the request came from a client.

        Returns:
            The subscription of each topic, in the order given, held before or new. Empty when
            the channel closed during the checks.
        """
        names = [topics] if isinstance(topics, str) else list(topics)
        if channel is not None:
            for restriction in self._channel_restrictions:
                await restriction(names, channel)
            if channel.isClosed():
                # Its disconnect handlers ran already, so nothing would remove the topics again.
                return []

        # Mutate the map without yielding. Hooks may subscribe or unsubscribe in turn.
        subscriptions = [
            self._hold(subscriber_id, topic, callback, channel) for topic in dict.fromkeys(names)
        ]
        await self.trigger_events(self._on_subscribe_events, subscriber_id, names)
        return subscriptions

    def _hold(
        self,
        subscriber_id: SubscriberId,
        topic: Topic,
        callback: EventCallback,
        channel: RpcChannel | None,
    ) -> Subscription:
        """Get the subscriber's matching subscription to the topic, adding it when missing."""
        subscriptions = self._topics.setdefault(topic, {}).setdefault(subscriber_id, [])
        for held in subscriptions:
            # Every subscribe call of a peer brings a new callback for the same connection.
            if held.channel is channel and (channel is not None or held.callback == callback):
                return held
        subscription = Subscription(
            id=self.gen_subscription_id(),
            subscriber_id=subscriber_id,
            topic=topic,
            callback=callback,
            channel=channel,
        )
        subscriptions.append(subscription)
        self._topics_held.setdefault(subscriber_id, {})[topic] = None
        return subscription

    async def unsubscribe(
        self, subscriber_id: SubscriberId, topics: TopicList | Topic | None = None
    ) -> None:
        """Remove matching subscriptions, or all for this subscriber if topics is None.

        Topics that the subscriber does not hold are skipped.
        """
        held = self._topics_held.get(subscriber_id, {})
        if topics is None:
            names = list(held)
        else:
            names = [topics] if isinstance(topics, str) else list(topics)
        known = [topic for topic in dict.fromkeys(names) if topic in held]
        for topic in known:
            del held[topic]
            subscribers = self._topics[topic]
            del subscribers[subscriber_id]
            if not subscribers:
                del self._topics[topic]
        if not held:
            self._topics_held.pop(subscriber_id, None)
        skipped = len(set(names)) - len(known)
        if skipped:
            logger.debug("Subscriber %s does not hold %d of the topics", subscriber_id, skipped)
        await self.trigger_events(self._on_unsubscribe_events, subscriber_id, names)

    @staticmethod
    async def trigger_events(
        event_callbacks: list[SubscriptionCallback], subscriber_id: SubscriberId, topics: TopicList
    ) -> None:
        """Run lifecycle hooks concurrently after the subscription map changes."""
        await asyncio.gather(*(callback(subscriber_id, topics) for callback in event_callbacks))

    async def trigger_callback(
        self,
        data: object,
        topic: Topic,
        subscriber_id: SubscriberId,
        subscription: Subscription,
    ) -> None:
        """Deliver an event without letting an application callback block other subscribers."""
        if subscription.callback is not None:
            try:
                await subscription.callback(subscription, data)
            except Exception as exc:  # noqa: BLE001 - arbitrary callback errors must be isolated.
                logger.warning(
                    "Subscriber %s callback for %s failed (%s)",
                    subscriber_id,
                    topic,
                    type(exc).__name__,
                )

    async def callback_subscribers(
        self,
        subscribers: Subscribers,
        topic: Topic,
        data: object,
        notifier_id: SubscriberId | None = None,
        *,
        override_topic: bool = False,
    ) -> None:
        """Deliver to a snapshot of matching listeners, excluding the original sender."""
        await asyncio.gather(
            *(
                self.trigger_callback(
                    data,
                    topic,
                    subscriber_id,
                    sub.model_copy(update={"topic": topic}) if override_topic else sub,
                )
                for subscriber_id, subscriptions in subscribers.items()
                if subscriber_id != notifier_id
                for sub in subscriptions
            )
        )

    async def notify(
        self,
        topics: TopicList | Topic,
        data: object = None,
        notifier_id: SubscriberId | None = None,
        channel: RpcChannel | None = None,
    ) -> None:
        """Check channel permissions, then deliver each topic to direct and wildcard listeners."""
        names = [topics] if isinstance(topics, str) else topics
        if channel is not None:
            for restriction in self._channel_restrictions:
                await restriction(names, channel)

        callbacks = []
        for topic in names:
            for key in dict.fromkeys((topic, ALL_TOPICS)):
                snapshot = {
                    identity: entries.copy()
                    for identity, entries in self._topics.get(key, {}).items()
                }
                if snapshot:
                    callbacks.append(
                        self.callback_subscribers(
                            snapshot, topic, data, notifier_id, override_topic=key == ALL_TOPICS
                        )
                    )
        await asyncio.gather(*callbacks)

    def register_subscribe_event(self, callback: SubscriptionCallback) -> None:
        """Call the hook with subscriber ID and topics after a subscription."""
        self._on_subscribe_events.append(callback)

    def register_unsubscribe_event(self, callback: SubscriptionCallback) -> None:
        """Call the hook with subscriber ID and topics after an unsubscribe."""
        self._on_unsubscribe_events.append(callback)
