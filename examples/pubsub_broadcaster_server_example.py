"""Run on two ports with a common BROADCAST_URL and GET /trigger on either one."""

import os

import uvicorn
from fastapi import FastAPI

from fastapi_websocket_pubsub import PubSubEndpoint

app = FastAPI()
endpoint = PubSubEndpoint(broadcaster=os.getenv("BROADCAST_URL", "postgres://localhost:5432/"))
endpoint.register_route(app)


@app.get("/trigger")
async def trigger_events() -> str:
    """Send the events to every server linked by the broadcaster."""
    await endpoint.publish(["guns", "germs"])
    await endpoint.publish("germs")
    await endpoint.publish("steel", data={"author": "Jared Diamond"})
    return "sent"


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")), ws="websockets-sansio")
