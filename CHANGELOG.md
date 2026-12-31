# Changelog

See the [PyPI release history][history] for distributions and [the migration guide][migration]
for changes to Python support and broker dependencies. Dates below are first upload dates.

## 2.0.3 · 2026-12-31

- The client connects again at once when a connection whose topics the server accepted is closed or
  lost, as in 1.0.1. Only when two of them in a row ended within 5 seconds, it first waits up to 1
  second. In 2.0.2 these waits grew up to 120 seconds. When a server closes, all its clients now try
  again at the same moment.
- While the server does not answer, the client waits 10 seconds at most between its attempts. In
  2.0.2 the limit was 120 seconds. After an outage, a server gets its clients back in less time, so
  more of them connect at once. The waits start anew after each connection that worked.
- A connect callback that raises an exception has waits of its own, of 10 seconds at most. If it
  fails because the connection was lost, for example during a request over HTTP to the same server,
  the client connects again at once.
- After a refusal the client waits 5 seconds at most, so a client whose token was repaired comes
  back sooner. In 2.0.2 the limit was 120 seconds after a handshake refused with status 401 or 403,
  and 30 seconds after close code 1008 or 1013. After a connection that worked for 5 seconds or
  more, these two codes no longer have a wait, so a client whose token expired asks again at once.
- After a handshake refused with status 401 or 403 the wait counts from the start of that attempt,
  not from its end, so the time that a server holds its refusal back is part of the wait. A random
  wait of up to 1 second always stays, so that clients refused together do not come back together.
- A server that does not answer `subscribe` no longer keeps the client waiting forever. After 120
  seconds, or after `default_response_timeout`, the client logs a warning, closes the connection and
  connects again. `await client.subscribe(...)` then raises `RpcChannelClosedException`. With
  `default_response_timeout` it raised `TimeoutError` before.
- The environment variables `WS_PUBSUB_MAX_WAIT_SECONDS` and `WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS`
  set other limits than these 10 and 5 seconds, and `WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS` another
  one than the 120 seconds. Each takes a number from 1 to 3600. A client reads them when it starts
  and logs the limits. A low first limit brings all clients back at almost the same moment after an
  outage.

## 2.0.2 · 2026-12-30

- The client connects again within a second after a server that accepted its topics closed the
  connection in order (1000, 1001 or 1012) after 5 seconds or more, however often that happens. In
  2.0.1, each connection that ended within 60 seconds made the next wait longer, so a client whose
  servers were replaced one after the other stayed away for longer each time.

## 2.0.1 · 2026-12-29

- The client no longer counts the attempts that failed in an outage once the server accepted its
  topics. In 2.0.0, a close within a minute after an outage could make it wait up to 120 seconds
  before it connected again. After close code 1008 or 1013 they still count.

## 2.0.0 · 2026-12-24

Read [the migration guide][migration] before you update. Clients and servers of 0.3 and 1.0 keep
working with this version.

Thanks for the pull requests behind parts of this version: @shaulk ([#63](https://github.com/permitio/fastapi_websocket_pubsub/pull/63)), @guyzyl
([#67](https://github.com/permitio/fastapi_websocket_pubsub/pull/67)), @roekatz ([#82](https://github.com/permitio/fastapi_websocket_pubsub/pull/82)), @daveads ([#84](https://github.com/permitio/fastapi_websocket_pubsub/pull/84)), @danyi1212
([#93](https://github.com/permitio/fastapi_websocket_pubsub/pull/93)), @vchomakov ([#95](https://github.com/permitio/fastapi_websocket_pubsub/pull/95)), @Taiwo-Sh ([#97](https://github.com/permitio/fastapi_websocket_pubsub/pull/97)) and
@Kyzgor ([#98](https://github.com/permitio/fastapi_websocket_pubsub/pull/98)). Thanks for the reports: @jorgeav527 ([#81](https://github.com/permitio/fastapi_websocket_pubsub/issues/81)) and
@Taiwo-Sh ([#96](https://github.com/permitio/fastapi_websocket_pubsub/issues/96)).

- Requires Python 3.11, FastAPI 0.135, Pydantic 2.12, websockets 17.4,
  `fastapi-websocket-rpc` 0.2 and `permit-broadcaster` 0.3.
- Each client gets its events on its own, in publish order. A client that falls too far behind is
  closed with status 1013.
- A subscriber holds each topic once, so an event arrives once.
- A client that holds a topic and `ALL_TOPICS` gets each event once, where the server sent it
  twice. In clients of 1.0.1 and earlier, the `ALL_TOPICS` callbacks also ran more often with every
  event. Only an update of the client fixes that.
- A refused call closes the connection with status 1008 and a reason.
- `TopicLimits` sets how many topics a client may hold and how long they may be. The defaults are
  50,000 topics of 4,096 characters.
- The broadcaster bridge keeps its reader through an outage, holds broadcasts until the backbone
  is back, and reports gaps through `on_disconnect`, `on_reconnect` and `on_give_up`.
- The bridge sends the broadcasts that wait in one call where `permit-broadcaster` can, so a burst
  takes fewer round trips.
- `PubSubEndpoint.register_route` starts the broadcaster bridge, as `main_loop` does.
- The client waits longer after each failed attempt, also when the server refuses the handshake
  with status 401 or 403. It stops at once when cancelled, and is ready only once the server
  accepted its topics.
- `PubSubEndpoint`, `EventNotifier` and `EventBroadcaster` have public hooks, so that a custom
  server needs no private names.

## 1.0.2 · 2026-12-24

- Requires `permit-broadcaster` below 0.3 and `fastapi-websocket-rpc` below 0.2, for applications
  that stay on 1.0. The code is the same as in 1.0.1.

## [1.0.1][v101] · 2025-06-26

Added `PubSubClient.unsubscribe` to stop receiving a topic without disconnecting.

## [1.0.0][v100] · 2025-06-12

Moved broker drivers into optional extras, raised the minimum versions to Python 3.9 and
`websockets` 14, and moved payload logging to debug level.

## 0.3

| Version | Date | Changes |
| --- | --- | --- |
| 0.3.9 | 2024-07-02 | Surfaced broadcaster connection failures and allowed newer WebSockets. |
| 0.3.8 | 2023-10-04 | Added Pydantic 2 support alongside Pydantic 1. |
| 0.3.7 | 2023-08-23 | Sent events to clients asynchronously. |
| 0.3.6 | 2023-08-16 | Raised the minimum broadcaster version to 0.2.5. |
| 0.3.5 | 2023-08-07 | Fixed context manager locking and allowed concurrent publication. |
| 0.3.4 | 2023-06-20 | Dropped Python 3.7 and updated the broadcaster dependency. |
| 0.3.3 | 2023-03-27 | Switched to Permit.io's broadcaster fork. |
| 0.3.2 | 2023-03-17 | Kept other clients connected when one disconnected. |
| 0.3.1 | 2022-09-04 | Removed the Uvicorn version restriction. |
| 0.3.0 | 2022-08-20 | Made handling of broadcaster disconnections configurable. |

## 0.2

| Version | Date | Changes |
| --- | --- | --- |
| 0.2.1 | 2022-06-06 | Declared Pydantic and WebSockets dependencies and updated WebSocket RPC. |
| 0.2.0 | 2022-02-22 | Introduced topic restrictions in the notifier. |

## 0.1

| Version | Date | Changes |
| --- | --- | --- |
| 0.1.21 | 2021-11-04 | Reduced log noise. |
| 0.1.20 | 2021-11-03 | Added subscription callbacks and optional remote channel IDs. |
| 0.1.19 | 2021-10-10 | Improved logging and updated WebSocket RPC. |
| 0.1.18 | 2021-04-10 | Created the publish lock on the active event loop. |
| 0.1.17 | 2021-04-07 | Separated broadcaster listening from sharing. |
| 0.1.16 | 2021-03-25 | Stopped reconnecting after a rejected WebSocket handshake. |
| 0.1.15 | 2021-03-22 | Allowed clients to subscribe to all topics. |
| 0.1.14 | 2021-03-15 | Waited for connection shutdown on disconnect. |
| 0.1.13 | 2021-03-10 | Exposed server-side subscriptions. |
| 0.1.12 | 2021-02-18 | Serialized broker publication and fixed mutable defaults. |
| 0.1.11 | 2021-02-16 | Updated callbacks and recovery from reader errors. |
| 0.1.10 | 2021-02-18 | Updated reconnect handling and its tests. |
| 0.1.9 | 2021-02-12 | Supported delayed readiness events. |
| 0.1.8 | 2021-02-12 | Created events on the running loop. |
| 0.1.7 | 2021-02-11 | Supported calling the client run loop directly. |
| 0.1.6 | 2021-02-10 | Exposed common types and integrated WebSocket RPC logging. |
| 0.1.5 | 2021-02-08 | Packaged the standalone Pub/Sub library. |

[history]: https://pypi.org/project/fastapi-websocket-pubsub/#history
[migration]: MIGRATION.md
[v101]: https://github.com/permitio/fastapi_websocket_pubsub/compare/1.0.0...1.0.1
[v100]: https://github.com/permitio/fastapi_websocket_pubsub/compare/0.3.9...1.0.0
