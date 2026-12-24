"""Run on two ports with a common BROADCAST_URL and GET /trigger on either one."""

import os

import uvicorn
from fastapi import FastAPI

from fastapi_websocket_pubsub import EventBroadcaster, PubSubEndpoint
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import WebSocketRpcEventNotifier

app = FastAPI()
bridge = EventBroadcaster(
    os.getenv("BROADCAST_URL", "postgres://localhost:5432/"), WebSocketRpcEventNotifier()
)
endpoint = PubSubEndpoint(broadcaster=bridge)
endpoint.register_route(app)


async def resync() -> None:
    """Bring clients up to date, since they missed events from other servers."""
    print("The broker is back")
    # With the ID of the bridge, the event reaches this server's clients only.
    await bridge.notifier.notify("resync", notifier_id=bridge.id)


bridge.on_reconnect(resync)


@app.get("/healthy")
async def healthy() -> bool:
    """Stay healthy while the bridge reconnects."""
    return bridge.is_healthy


@app.get("/trigger")
async def trigger_events() -> str:
    """Send the events to every server linked by the broadcaster."""
    await endpoint.publish(["guns", "germs"])
    await endpoint.publish("germs")
    await endpoint.publish("steel", data={"author": "Jared Diamond"})
    return "sent"


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")), ws="websockets-sansio")
