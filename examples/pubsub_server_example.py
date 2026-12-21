"""Start this server and the example client, then GET /trigger."""

import os

import uvicorn
from fastapi import FastAPI

from fastapi_websocket_pubsub import PubSubEndpoint

app = FastAPI()
endpoint = PubSubEndpoint()
endpoint.register_route(app)


@app.get("/trigger")
async def trigger_events() -> str:
    """Send two topic updates followed by a final event with data."""
    await endpoint.publish(["guns", "germs"])
    await endpoint.publish("germs")
    await endpoint.publish("steel", data={"author": "Jared Diamond"})
    return "sent"


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")), ws="websockets-sansio")
