# Migrating to 2.0

These changes apply when you move from 1.0 to 2.0. For a move from 0.x, read
[the steps to 1.0](#migrating-from-0x-to-10) first.

Clients and servers of 0.3, 1.0 and 2.0 work together, so you can update them one at a time.
One call differs: a server before 1.0.1 cannot drop a single topic and never answers
`await client.unsubscribe(...)`. A client of 2.0 waits 10 seconds, raises
`RpcChannelClosedException` and connects again without the topic. It misses the events sent in
that time. A client of 1.0.1 waits forever, so update such servers before you use this call.

## Requirements

2.0 requires Python 3.11 or newer, Pydantic 2, `fastapi-websocket-rpc` 1.0 and, for a
broadcaster, `permit-broadcaster` 0.3. Read
[the changes of `fastapi-websocket-rpc`][rpc] if your application uses it directly. Check
[`pyproject.toml`](pyproject.toml) for all dependency bounds. Pass client connection hooks,
`server_uri`, endpoint remote ID and disconnect options as keyword arguments. So are `sync` and
`notifier_id` of `publish`, `wait_on_reader` of `run` and `start_client`, and `create_event` of
`wait_until_ready`.

## Subscriptions and delivery

- A subscriber holds each topic once. Subscribing again with the same callback, or again from
  the same client connection, returns the subscription held before, and a published event
  arrives once. Two different callbacks of server code under one subscriber ID are both kept.
- A client that holds a topic and `ALL_TOPICS` gets one message for each event on that topic,
  where 1.0.1 sent two. Its callbacks for the topic and for `ALL_TOPICS` run on that message.
- `EventNotifier.unsubscribe` skips topics the subscriber does not hold and leaves the caller's
  list unchanged. With no topics given, unsubscribe hooks get the topics that this subscriber
  held, where 1.0.1 passed every topic of the notifier.
- A client's `unsubscribe` passes its connection to `EventNotifier.unsubscribe` as a third
  argument, `channel`. A subclass that overrides this method must accept it.
- `WebSocketRpcEventNotifier`, the default of an endpoint, hands an event to each client
  connection and does not wait for the client. `publish` returns once callbacks of server code
  ended, so it no longer tells that a client got the event. Each client gets events in publish
  order, with the data as it was at the time of the publish. With a plain `EventNotifier`,
  `publish` waits for the clients.
- A client that falls too far behind is closed with status 1013 and unsubscribed. It should
  connect again and catch up. Pass `WebSocketRpcEventNotifier(DeliveryLimits(...))` to change
  the limits: `reply_timeout` (60 seconds without any acknowledgement while events are
  pending), `max_pending_bytes` (64 MiB, where each event counts as its JSON data, its topic
  and 1 KiB) and `max_pending` (no limit). None disables a limit.
- A notifier subclass can use `restrict`, `topics_of` and `forget`, and override `deliver` to
  observe or change each delivery. `callback_subscribers` is gone; override `deliver` instead.
  `deliver` does not see messages that were still queued when a client left or fell too far
  behind. Override `undelivered` to count those.

## Broadcaster outages

- `EventBroadcaster` keeps its reader through an outage of the broker and reconnects with a
  backoff. Clients stay connected, also with `ignore_broadcaster_disconnected=False`. Pass
  `max_retries` to end the reader after that many failed attempts in a row.
- Entering the bridge no longer raises when the broker is unreachable. It waits for the first
  attempt, at most `operation_timeout` seconds, and the reader keeps trying. A URL without a
  backend or a missing driver now raises when you create the `EventBroadcaster`.
- `wait_until_done()` and the reader task no longer raise a driver error. They return after the
  reader gave up.
- `BroadcasterAlreadyStarted` is gone from `fastapi_websocket_pubsub.event_broadcaster`. Nothing
  raised it. Starting a reader twice returns the running one.
- Messages from other servers are missed during an outage. Register `on_reconnect` to bring
  subscribers up to date after it. `on_disconnect` and `on_give_up` report the other changes.
- Broadcasts that could not be sent are held in memory, up to `buffer_size` messages and
  `buffer_max_bytes` bytes, and sent in order after the outage. Before, they were lost. Set
  `buffer_size=0` to keep it that way. A held broadcast can arrive twice when its connection was
  lost before the broker confirmed it. Local subscribers get every message at once, as before.
- After a lost subscription, new broadcasts are held too, until `settle_seconds` after the
  reconnect, so other servers get them about two seconds late instead of missing them.
- `buffer_size` and `buffer_max_bytes` also drop the oldest broadcasts, with one warning, when a
  slow broker keeps them waiting for longer than `operation_timeout`.
- `on_give_up` and `on_reconnect` wait for the `on_disconnect` callbacks of the same outage, so an
  `on_disconnect` callback that never returns blocks them.

## Refused calls and client publications

- A refused `subscribe`, `unsubscribe` or `publish` of a client closes its connection with status
  1008 and the reason. In 1.0.1 the call returned `False` and the client stayed connected, so an
  application that reads that `False` must now handle the closed connection. A client waiting for
  the reply gets `RpcChannelClosedException`.
- A client of an earlier release connects again right after a refusal and repeats the call. Give
  it topics it may use, or refuse it in the route before accepting the WebSocket.
- A channel restriction refuses by raising. `RpcRefusedError(reason, code=1008)` from
  `fastapi_websocket_rpc` sends its reason to the client, so keep private details out of it. Any
  other exception refuses with a generic reason and is logged by type.
- `topics` from a client must be a list of strings, one string or nothing. Repeated topics count
  once.
- Restrictions also run before the reply to `publish(sync=False)`, where 1.0.1 replied `True`
  first. A notifier subclass that checks clients in `notify` must move the check to a channel
  restriction or to `restrict`, because the background publication carries no channel.
- `publish(sync=True)` replies once the event is handed to the delivery of every subscribed client
  and the callbacks of this server have run. It no longer waits for other clients to acknowledge.
- A publication that started finishes even if its client disconnects. While 100 of those with
  `sync=False` run for one client, its next one is accepted once one of them ended.
- An exception from a subscribe or unsubscribe hook closes the connection with status 1011.

## Endpoint hooks

- `PubSubEndpoint` accepts `connection_manager`, `delivery_limits` and `on_error`. Replace code
  that assigned to `endpoint.endpoint.manager` or to private lists of the RPC endpoint.
- `methods_class` may be any callable that takes the notifier and returns
  `RpcEventServerMethods`. `endpoint.notify` calls `endpoint.publish`, so a subclass overrides
  `publish` alone. As before, publications of clients reach neither: override `publish` of the
  methods class for them.
- With `rpc_channel_get_remote_id=True` on the methods class, a client no longer gets the events
  it publishes itself. Without that option it never did.
- When a client disconnects, the endpoint calls `notifier.forget(subscriber_id, channel)`. A
  notifier subclass that overrides `unsubscribe` to track clients that left must override
  `forget` too.
- With `ignore_broadcaster_disconnected=False`, clients are closed with status 1013 when the
  broadcast reader ends. Before, the connection ended without a close frame.

## Client lifecycle

- Cancelling the task that runs a client ends it in every phase. Version 1.0.1 retried a
  cancelled connection attempt.
- `await client.disconnect()` also ends a pending connection attempt and the wait before the
  next one. It no longer raises the error of a client that failed or was cancelled. Use
  `await client.wait_until_done()` to get that error.
- A client runs once at a time. `run()` and `start_client()` raise
  `PubSubClientInvalidStateException` while it runs. Version 1.0.1 started a second run, and
  both used the same state.
- `disconnect()` returns at once when a callback calls it. The client then cancels its running
  connect and topic callbacks, and waits for the disconnect callbacks.
- A connect callback is cancelled when its connection closes or when another connect callback
  fails. Handle `asyncio.CancelledError` in a `finally` block when it holds resources.

## Client reconnection

- The client retries every failed attempt, also a handshake refused with 401 or 403. Version
  1.0.1 raised after a refused handshake. To get that error, and the retries of every other
  failure, pass the configuration of the RPC client:
  `PubSubClient(retry_config=WebSocketRpcClient.DEFAULT_RETRY_CONFIG)`.
- An error in the configuration ends the client at once: a URI that is not a WebSocket URL, an
  unknown connection option such as `extra_headers`, or a missing extra. `run()` raises the
  error, and it is the cause of the one from `wait_until_ready()`. Version 1.0.1 tried again
  forever.
- The wait between attempts is random, up to 1 second at first, and up to twice as long after
  each failure, 120 seconds at most. A connection that closes within 60 seconds counts as a
  failure. In 1.0.1 the client connected again at once after a close.
- After close code 1008 or 1013 the client always waits, 30 seconds at most.
- When a `retry_config` has a `stop` condition, the error of the last attempt ends the client.
  Version 1.0.1 started over.
- The RPC library logs the reason of a failed attempt or an abnormal close as one warning.
  The client logs each connection and the next wait at INFO, with the host and port of the
  server only. A client started with `start_client` that ends for good logs an error.

## Client readiness and types

- A client whose topics the server refuses is not ready. It closes the connection and tries again
  after a wait. In 1.0.1 it reported that it was ready and got no events. With `retry_config=False`
  the client ends with `SubscriptionsRefusedError`, a `PubSubClientException`, whatever the
  release of the server. A server of 2.0 adds its reason.
- `await client.subscribe(...)` on a client that is ready raises `SubscriptionsRefusedError` too
  when a server of 2.0 refuses the topic. An earlier server still replies `False`.
- Callbacks are typed `Callable[..., Awaitable[object]]`: any async function, whatever it returns.
  `on_connect` and `on_disconnect` accept any sequence. `methods_class` accepts a class or a
  factory that takes the client.

`await client.wait_until_ready()` raises `PubSubClientInvalidStateException` when the client
stopped, because its connection failed or because it was disconnected or cancelled. In 1.0.1 it
waited forever.

# Migrating from 0.x to 1.0

These changes apply to the [published 1.0 series][history]. For an agent-assisted upgrade, use
[the 1.0 migration skill][skill].

## P1. Check Python and WebSockets

The 1.0 releases require Python 3.9 or later and `websockets` 14 or later. Check application
manifests, server images and CI before refreshing the lockfile. A project pinned to Python 3.8
may still resolve an older 0.x release. Check the actual environment after installing.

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

Keep the `fastapi_websocket_pubsub` import. Await readiness before publishing. A client callback
accepts both `topic` and `data` keywords. The 1.0.1 client can unsubscribe while connected.
A failed callback or hook is one error line with the type of its exception and the line of your
code that raised it, without a traceback. Update alerts that match the messages of 1.0.1.

[history]: https://pypi.org/project/fastapi-websocket-pubsub/#history
[skill]: skills/fastapi-websocket-pubsub-1-migration/SKILL.md
[rpc]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/MIGRATION.md
