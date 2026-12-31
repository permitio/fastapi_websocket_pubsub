# Migrating to 2.0

These steps move an application from 1.0 to 2.0, the ones that stop it from running first. From
0.x, take [the steps to 1.0](#migrating-from-0x-to-10) before them. For an agent-assisted
upgrade, use [the 2.0 migration skill][skill2].

Clients and servers of 0.3, 1.0 and 2.0 work together, so you can update them one at a time and in
any order. One call is an exception: a server before 1.0.1 never answers
`await client.unsubscribe(...)`. Update such servers before you use it. A client of 2.0 raises
`RpcChannelClosedException` after 30 seconds and connects again without the topic, but misses the
events of that time. Pass `default_response_timeout` to `PubSubClient` for a shorter wait.

| Your application | Steps |
| --- | --- |
| Every application | [1](#1-update-the-requirements), [2](#2-replace-what-was-removed) |
| Runs a client | [3](#3-check-how-the-client-connects), [4](#4-check-how-the-client-stops) |
| Runs a server | [5](#5-handle-refused-calls), [6](#6-check-delivery-to-clients) |
| Subclasses a notifier, the RPC methods or the endpoint | [7](#7-update-subclasses) |
| Shares events through a broker | [8](#8-check-the-broadcaster) |

## 1. Update the requirements

2.0 needs Python 3.11, FastAPI 0.135, Pydantic 2.12 (2.14 on Python 3.15), `websockets` 17.4,
`fastapi-websocket-rpc` 0.2 and `permit-broadcaster` 0.3, or later versions. The extras for the
broker drivers keep their names. Read [the changes of `fastapi-websocket-rpc`][rpc] too if your
application imports it or passes its options to `PubSubClient`.

Keep FastAPI, Starlette and Pydantic up to date yourself. The version ranges of this package also
accept older releases, which may have known vulnerabilities.

## 2. Replace what was removed

Pass these arguments by keyword, also in the `super()` calls of a subclass:

| Call | Keyword only |
| --- | --- |
| `PubSubClient(...)` | `on_connect`, `on_disconnect`, `server_uri` |
| `PubSubClient.publish`, `RpcEventServerMethods.publish` | `sync`, `notifier_id` |
| `PubSubClient.run`, `PubSubClient.start_client` | `wait_on_reader` |
| `PubSubClient.wait_until_ready` | `create_event` |
| `PubSubEndpoint(...)` | `rpc_channel_get_remote_id`, `ignore_broadcaster_disconnected` |
| `RpcEventServerMethods(...)` | `rpc_channel_get_remote_id` |
| `EventBroadcaster(...)` | `is_publish_only` |
| `EventBroadcaster.get_context` | `listen`, `share` |

Replace these names:

| Before | Now |
| --- | --- |
| `fastapi_websocket_pubsub.util` | The methods of Pydantic 2 models |
| `self.logger` in a subclass of the RPC methods | A logger of your application |
| `BroadcasterAlreadyStarted` | Nothing raised it. Remove its `except` clause |
| `EventNotifier.callback_subscribers` | Override `EventNotifier.deliver` |
| `EventNotifier._topics` | `EventNotifier.topics_of(subscriber_id)` |
| `EventBroadcaster._notifier`, `_id`, `_channel`, `_is_publish_only` | `notifier`, `id`, `channel`, `is_publish_only` |
| Overriding `EventBroadcaster.__broadcast_notifications__` | Override `send_broadcast` |
| Overriding `EventBroadcaster.__read_notifications__` | Override `receive_broadcast` |
| Assigning `endpoint.endpoint.manager` | `PubSubEndpoint(connection_manager=...)` |
| Changing the callback lists of the RPC endpoint | `on_connect`, `on_disconnect` and `on_error` of `PubSubEndpoint` |

These calls now raise an exception:

- `PubSubClient(topics)` without a callback raises `ValueError`.
- `run()` and `start_client()` raise `PubSubClientInvalidStateException` while the client runs.
  Version 1.0.1 started a second run that shared the state of the first.
- `PubSubEndpoint(notifier=..., broadcaster=bridge)` raises `ValueError` unless both use the same
  notifier. With `broadcaster=bridge` alone, the endpoint uses the notifier of the bridge.
- `EventBroadcaster` and `PubSubEndpoint(broadcaster=url)` raise `ValueError` for a URL without a
  backend, and `ImportError` for a missing driver. Version 1.0.1 raised them when it connected.

The package now has type information. A callback is any async function, whatever it returns:
`Callable[..., Awaitable[object]]`. `broadcast_type` is any callable that takes the URL and returns
a `Broadcast`.

The log messages changed, so update alerts that match them. A failed callback or hook is one error
line without a traceback. It names the exception type and the line of your code that raised it.

## 3. Check how the client connects

- **Waits after a connection.** When a connection whose topics the server accepted is closed or
  lost, the client connects again at once, as version 1.0.1 did. Only when two of them in a row
  ended within 5 seconds, it first waits a random time of up to 1 second. In 2.0.0 to 2.0.2 these
  waits grew up to 120 seconds.
- **Waits after a failed attempt.** They are random: up to 1 second at first, then up to twice as
  long after each failure, and 10 seconds at most. The limit was 120 seconds before 2.0.3, also in
  1.0.1. The waits start again from up to 1 second once a connection worked.
- **Waits after a refusal.** After close code 1008 or 1013 the client waits, 5 seconds at most (30
  seconds before 2.0.3). Since 2.0.3 it connects again at once if the connection had worked for 5
  seconds or more. Version 1.0.1 did so after each close of an open connection.
- **Other limits.** Since 2.0.3 the environment variables `WS_PUBSUB_MAX_WAIT_SECONDS` and
  `WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS` replace the 10 and the 5 seconds. [The README][limits] has
  their range and the effect of a low value.
- **Refused handshakes.** The client also keeps trying after status 401 or 403, with waits of 5
  seconds at most (120 seconds before 2.0.3). Since 2.0.3 they count from the start of the refused
  attempt, but a random wait of up to 1 second always stays. Version 1.0.1 tried again without a
  wait. To end the client with the error instead, pass the options of the RPC client. They still
  retry other failed connections.

  ```python
  from fastapi_websocket_rpc import WebSocketRpcClient

  client = PubSubClient(retry_config=WebSocketRpcClient.DEFAULT_RETRY_CONFIG)
  ```

- **Configuration errors.** A URI that is not a WebSocket URL, an unknown connection option such as
  `extra_headers`, or a missing extra ends the client at once. `run()` raises the error, and it is
  the cause of the one from `wait_until_ready()`. Version 1.0.1 tried again forever.
- **Your own `retry_config`.** When its `stop` condition is met, the error of the last attempt ends
  the client. Version 1.0.1 started over. Its `wait` holds between the attempts to connect, and the
  waits above after an open connection ended.
- **Readiness.** The client is ready once the server accepted its topics. If the server refuses
  them, the connection closes and the client tries again after a wait. With `retry_config=False`
  the client ends with `SubscriptionsRefusedError`.
- **Silent servers.** Since 2.0.3 a server has 120 seconds to answer `subscribe`. The environment
  variable `WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS` sets another limit, and `default_response_timeout`
  goes before both. Then the client closes the connection and connects again, and
  `await client.subscribe(...)` raises `RpcChannelClosedException`. With `retry_config=False`,
  `run()` raises it too if the answer is missing while the client connects. Before, the client
  waited forever. With `default_response_timeout`, `await client.subscribe(...)` raised
  `TimeoutError` and left the connection open.
- **Failures.** `await client.wait_until_ready()` raises `PubSubClientInvalidStateException` when
  the client ended because its connection failed, or when it is disconnected or cancelled during
  the wait.

## 4. Check how the client stops

- Cancelling the task that runs a client ends it in every phase. Version 1.0.1 retried a cancelled
  connection attempt.
- `await client.disconnect()` also ends a connection attempt and the wait before the next one. It no
  longer raises the error of a client that failed or was cancelled. `await client.wait_until_done()`
  does.
- In a callback, `disconnect()` returns at once. The client then cancels its running connect and
  topic callbacks, and waits for the disconnect callbacks.
- A connect callback is cancelled when its connection closes or when another connect callback
  fails. If it holds resources, release them in a `finally` block.

## 5. Handle refused calls

A server now closes the connection of a client whose `subscribe`, `unsubscribe` or `publish` it
refuses, with status 1008 and a reason. Before, the call returned `False` and the client stayed
connected.

- **In a client,** replace a check for `False` with handling of the closed connection. A refused
  `publish` or `unsubscribe` raises `RpcChannelClosedException` from `fastapi_websocket_rpc`. A
  refused `subscribe` raises `SubscriptionsRefusedError`. The client keeps a refused topic and asks
  again on every connection, so unsubscribe it. Keep the check for `False` while a server of an
  earlier release is in use.
- **In a server,** clients of earlier releases connect again right after a refusal and repeat the
  call. Give them topics they may use, or refuse them in the route before you accept the WebSocket.
- **In a channel restriction,** raise `RpcRefusedError(reason)` from `fastapi_websocket_rpc` to tell
  the client why, and keep private details out of the reason. Any other exception refuses with a
  generic reason.
- **A refused `publish(sync=False)`** closes the connection too.
- `topics` from a client must be a list of strings, one string or nothing. Anything else is refused,
  and so is a topic with half of a surrogate pair, which no event could carry.
- **Topic limits.** A client may hold 50,000 topics, and one call may name as many. A topic may have
  4,096 characters. A call past a limit is refused. Change the limits with
  `PubSubEndpoint(topic_limits=TopicLimits(max_topics=..., max_length=...))`. None turns one off.
  With your own notifier, pass `topic_limits` to the notifier instead. Server code has no limits.
- An exception from a subscribe or unsubscribe hook closes the connection with status 1011.

## 6. Check delivery to clients

- **`publish` does not wait for clients.** It returns when the event is queued for each client and
  the callbacks of this server have ended. This also holds for the reply to a client's
  `publish(sync=True)`. If you need to know that a client got an event, let the client answer.
- **Pause when you publish in bulk.** One burst of more than about 65,000 small events can pass the
  64 MiB limit below, even for a client that keeps up otherwise. Pause between chunks, for example
  `await asyncio.sleep(2)` after every 10,000 events, or raise `max_pending_bytes`. The limit is per
  client. Data with many small values can take several times its JSON size in memory.
- **A slow client is closed.** After 60 seconds without an acknowledgement, or with more than 64 MiB
  waiting for one, the server closes the client with status 1013 and unsubscribes it. The client
  should connect again and catch up. Change the limits with
  `PubSubEndpoint(delivery_limits=DeliveryLimits(...))`: `reply_timeout`, `max_pending_bytes` and
  `max_pending`, which is not set by default. None disables a limit. In bytes, each event counts
  as its JSON data, its topic and 1 KiB.
- **Order and content.** Each client gets events in publish order, with the data as it was at the
  time of the publish.
- **Each topic counts once.** A client that subscribes twice to a topic gets each event once. The
  same holds for a callback of server code. Two different callbacks under one subscriber ID both
  get the event. A client that holds a topic and `ALL_TOPICS` gets one message for both, and runs
  the callbacks of both.
- **A publication of a client** that passed the restrictions finishes even if the client
  disconnects. If the client leaves before that, nothing is published. A client can have 100
  publications running, with or without a reply. Its next one waits until one ended.
- An endpoint with a plain `EventNotifier` waits for every client. Use
  `WebSocketRpcEventNotifier`, the default.

## 7. Update subclasses

- **`trigger_callback` of a notifier** runs only for callbacks of server code. Override `deliver`
  to see deliveries to clients too, and `undelivered` to count the messages that a client had not
  acknowledged when its connection ended.
- **`unsubscribe` of a notifier** gets the connection of the client as a third argument, `channel`.
  When a client disconnects, the endpoint calls `forget(subscriber_id, channel)` instead. A subclass
  that tracks clients must override both.
- **Unsubscribe hooks** of a client that disconnects now get only the topics that it held.
- **`notify` of a notifier** gets no channel for a publication with `sync=False`. Move checks of
  clients to a channel restriction or to `restrict`.
- **A subclass of `RpcEventServerMethods`** refuses a call by raising `RpcRefusedError`.
  `parse_topics(topics, self.event_notifier.topic_limits)` returns the topics of a call as a list.
  `methods_class` also takes a function that returns the methods.
- **`notify` of an endpoint** calls `publish`, so override `publish` alone. As before, publications
  of clients reach neither. Override `publish` of the RPC methods for them.
- **`rpc_channel_get_remote_id=True` on the RPC methods** no longer sends a client the events that
  it publishes itself. Without that option it never got them.

## 8. Check the broadcaster

- **`register_route` starts the bridge.** In 1.0.1 only `main_loop` did, so a server that used
  `register_route` got no events from other servers. Code that enters the bridge for this reason
  is no longer needed.
- **Clients stay connected during an outage of the broker,** also with
  `ignore_broadcaster_disconnected=False`. The bridge reconnects with a backoff and tries forever.
  With `max_retries` it gives up after that many failed attempts in a row. Clients are then closed
  with status 1013 if `ignore_broadcaster_disconnected` is False.
- **Events of other servers are missed during an outage.** Register `on_reconnect` to bring
  subscribers up to date. `on_disconnect` and `on_give_up` report the other changes. The callbacks
  of `on_disconnect` must return: the ones of `on_reconnect` and `on_give_up` wait for them. A
  broker that cannot be reached when the first client arrives counts as an outage too.
- **Events of this server are held** during an outage, up to 10,000 messages and 64 MiB. Before,
  they were lost. The bridge sends them in order 2 to 5 seconds after the reconnect, later after a
  longer outage. `settle_seconds` and `backoff_max` set these times. New events wait until then
  too, so that other servers get them late instead of missing them.
  Clients of this server get every event at once. A held event can arrive twice. Set
  `buffer_size=0` to hold none.
- **A slow broker can lose events.** When events wait for longer than `operation_timeout`, the
  same limits apply, and the oldest are dropped with one warning. Before that time, up to 4 times
  both limits may wait, and at least 1,000 events and 4 MiB, also with `buffer_size=0`.
- **The end of the bridge can take longer.** When the last listener leaves, callbacks of server code
  that still handle events of other servers get `operation_timeout` seconds. The bridge then cancels
  them with one warning. Leaving the bridge waits for them, so do not close it from such a callback.
  It then tries to send what is held, for at most `operation_timeout` seconds more.
- **An unreachable broker raises no error.** Entering the bridge waits for the first attempt, at
  most `operation_timeout` and never more than 5 seconds, and the bridge keeps trying. The reader
  task returns after it gave up. Use `is_healthy` in a health check.
- **Remove your own reconnects** around the bridge. They compete with the ones of the library.

# Migrating from 0.x to 1.0

These changes apply to the [published 1.0 series][history]. For an agent-assisted upgrade, use
[the 1.0 migration skill][skill].

## P1. Check Python and WebSockets

The 1.0 releases require Python 3.9 or later and `websockets` 14 or later. Check application
manifests, server images and CI before refreshing the lockfile. A project pinned to Python 3.8
may still resolve an older 0.x release. Check the actual environment after installing.
With `websockets` 14, `PubSubClient` takes `additional_headers` instead of `extra_headers`.

```sh
uv pip show fastapi-websocket-pubsub
```

## P2. Choose broker drivers

The 0.3 releases installed all broker drivers. In 1.0, single-process applications can keep
the base requirement. A server passing a broadcaster URL must select the corresponding extra.

| Broker | Requirement for the 1.0 series |
| --- | --- |
| Redis | `fastapi-websocket-pubsub[redis]>=1.0,<1.1` |
| PostgreSQL | `fastapi-websocket-pubsub[postgres]>=1.0,<1.1` |
| Kafka | `fastapi-websocket-pubsub[kafka]>=1.0,<1.1` |
| Multiple drivers | `fastapi-websocket-pubsub[all]>=1.0,<1.1` |

Install the extra on every participating worker. Start two workers with a test broker, subscribe
on one, publish through the other, and check that the subscriber receives the expected message.

## P3. Check subscriptions and logging

If your 0.x server ran Pydantic 1, events that contain models change with Pydantic 2: a `Decimal`
arrives as a string instead of a number, and a UTC time ends with `Z` instead of `+00:00`.

Keep the `fastapi_websocket_pubsub` import. Await readiness before publishing. A client callback
accepts both `topic` and `data` keywords. The 1.0.1 client can unsubscribe while connected.
Payload logs moved to debug level. Use a synthetic event in tests and avoid enabling debug logs
on sensitive topics.

[history]: https://pypi.org/project/fastapi-websocket-pubsub/#history
[limits]: README.md#limit-the-waits
[skill]: skills/fastapi-websocket-pubsub-1-migration/SKILL.md
[skill2]: skills/fastapi-websocket-pubsub-2-migration/SKILL.md
[rpc]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/MIGRATION.md
