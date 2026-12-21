from fastapi_websocket_pubsub.event_notifier import EventNotifier


class WebSocketRpcEventNotifier(EventNotifier):
    """Default notifier for WebSocket RPC endpoints."""
