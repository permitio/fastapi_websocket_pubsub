"""Released packages talk to this checkout, in their own environments and over real sockets."""

import json
import re
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Lock, Thread
from typing import TYPE_CHECKING, NamedTuple, cast

import pytest
from typing_extensions import override
from websockets.sync.client import connect
from websockets.sync.server import serve

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO

    from websockets.sync.server import ServerConnection

PEER = Path(__file__).with_name("released_peer.py")
CURRENT = sys.executable
# Each release with a Python and with dependencies of its time, as its installations have them.
# 0.3.7 brings Pydantic 1. A server before 1.0.1 has no unsubscribe method.
RELEASES = {"1.0.1": ("3.13", "2025-07-05"), "0.3.7": ("3.11", "2023-09-01")}

pytestmark = [pytest.mark.wire_compat, pytest.mark.timeout(180)]


class Pythons(NamedTuple):
    """Interpreters of the server and of the client."""

    server: str
    client: str


def install(version: str, environment: Path) -> str:
    python, released_before = RELEASES[version]
    interpreter = environment / "bin" / "python"
    uv = ["uv", "--no-config", "--quiet"]
    subprocess.run([*uv, "venv", "--python", python, environment], check=True)
    packages = [f"fastapi-websocket-pubsub=={version}", "uvicorn"]
    options = ["--python", interpreter, "--exclude-newer", released_before]
    subprocess.run([*uv, "pip", "install", *options, *packages], check=True)
    return str(interpreter)


@pytest.fixture(scope="session")
def latest_release(tmp_path_factory: pytest.TempPathFactory) -> str:
    return install("1.0.1", tmp_path_factory.mktemp("released"))


@pytest.fixture(scope="session")
def old_release(tmp_path_factory: pytest.TempPathFactory) -> str:
    return install("0.3.7", tmp_path_factory.mktemp("released"))


@pytest.fixture(params=["latest_release", "old_release"])
def released(request: pytest.FixtureRequest) -> str:
    return cast("str", request.getfixturevalue(request.param))


@pytest.fixture(params=["released server", "released client"])
def pythons(request: pytest.FixtureRequest, released: str) -> Pythons:
    if request.param == "released server":
        return Pythons(released, CURRENT)
    return Pythons(CURRENT, released)


def command(python: str, *arguments: str) -> list[str]:
    # -P keeps this checkout out of the import path of the released package.
    return [python, "-P", str(PEER), *arguments]


@contextmanager
def running_server(python: str, *arguments: str) -> "Generator[str]":
    with subprocess.Popen(
        command(python, "server", *arguments), stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stdout is not None
            yield f"ws://127.0.0.1:{int(process.stdout.readline())}/pubsub"
        finally:
            # A released server can hang when it is asked to stop.
            process.kill()


def run_client(python: str, scenarios: str, *uris: str) -> dict[str, object]:
    result = subprocess.run(
        command(python, "client", scenarios, *uris),
        stdout=subprocess.PIPE,
        text=True,
        timeout=120,
        check=True,
    )
    # Releases with Pydantic 1 send NaN and Infinity as they are, the others send null.
    results = json.loads(result.stdout, parse_constant=lambda _: None)
    return cast("dict[str, object]", results)


def exchange(pythons: Pythons, scenarios: str, *server_options: str) -> dict[str, object]:
    with running_server(pythons.server, *server_options) as uri:
        return run_client(pythons.client, scenarios, uri)


EXCHANGES = {
    "events": [[True] * 4, True, [["orders", None], ["orders", "background"], ["orders", 7]], True],
    "all_topics": [["orders", 1], ["others", 2]],
    "own_events": [[["orders", "other"]], True],
    "burst": True,
    "background_burst": True,
    "big_event": 1_000_000,
    "keep_alive": [["orders", "still here"]],
}


def test_events_both_ways(pythons: Pythons) -> None:
    assert exchange(pythons, ",".join(EXCHANGES)) == EXCHANGES


def test_remote_channel_ids(pythons: Pythons) -> None:
    results = exchange(pythons, "events,all_topics", "--remote-id")
    assert results == {name: EXCHANGES[name] for name in results}


def test_topics_added_and_removed_while_connected(latest_release: str) -> None:
    expected = {"later_topics": [True, True, True, [["orders", 1], ["orders", 3]]]}
    assert exchange(Pythons(latest_release, CURRENT), "later_topics") == expected
    assert exchange(Pythons(CURRENT, latest_release), "later_topics") == expected


def test_topic_leaves_a_server_without_unsubscribe(old_release: str) -> None:
    expected = {"later_topics": [True, "closed", True, [["orders", 1], ["orders", 3]]]}
    assert exchange(Pythons(old_release, CURRENT), "later_topics") == expected


def test_released_server_refuses(released: str) -> None:
    results = exchange(Pythons(released, CURRENT), "refused_publish,refused_subscription")
    assert results == {
        "refused_publish": [[False, True], [["orders", "after"]]],
        "refused_subscription": ["SubscriptionsRefusedError", False],
    }


def test_released_client_connects_again_after_a_refusal(released: str) -> None:
    results = exchange(Pythons(CURRENT, released), "refused_publish")
    assert results == {"refused_publish": [["closed", "closed"], [["orders", "after"]]]}


@pytest.mark.parametrize("new_client", [False, True])
def test_client_follows_a_server_upgrade(released: str, *, new_client: bool) -> None:
    client = CURRENT if new_client else released
    with running_server(released) as uri:
        process = subprocess.Popen(
            command(client, "client", "listen", uri), stdout=subprocess.PIPE, text=True
        )
        assert process.stdout is not None
        assert process.stdout.readline() == "ready\n"
    with process, running_server(CURRENT, "--port", uri.split(":")[2].partition("/")[0]) as uri:
        try:
            assert process.stdout.readline() == "ready\n"
            run_client(CURRENT, "all_topics", uri)
            assert json.loads(process.stdout.readline()) == ["orders", 1]
        finally:
            process.kill()


class Relay(ThreadingTCPServer):
    """A stand-in for a broker, which sends every line it gets to every connection."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), RelayConnection)
        self.lock = Lock()
        self.connections: list[IO[bytes]] = []
        self.broadcasts: list[str] = []

    @property
    def option(self) -> str:
        return f"--relay={self.server_address[1]}"


class RelayConnection(StreamRequestHandler):
    @override
    def handle(self) -> None:
        relay = cast("Relay", self.server)
        connection = cast("IO[bytes]", self.wfile)
        with relay.lock:
            relay.connections.append(connection)
            connection.write(b"connected\n")
        # A server that is killed resets its connections.
        with suppress(ConnectionError):
            for line in self.rfile:
                with relay.lock:
                    relay.broadcasts.append(json.loads(line)[1])
                    for receiver in relay.connections:
                        with suppress(OSError):
                            receiver.write(line)
        with relay.lock:
            relay.connections.remove(connection)


@pytest.fixture
def relay() -> "Generator[Relay]":
    with Relay() as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_old_and_new_server_share_a_broker(released: str, relay: Relay) -> None:
    with (
        running_server(released, relay.option) as old,
        running_server(CURRENT, relay.option) as new,
    ):
        for first, second in ((old, new), (new, old)):
            one, two = ["orders", "from one"], ["orders", "from two"]
            results = run_client(CURRENT, "two_servers", first, second)
            assert results == {"two_servers": [[one], [one], [two], [two], True, True]}
            across = run_client(CURRENT, "server_data", first, second)
            # Releases with Pydantic 1 encode decimals and dates in another way.
            assert across == run_client(CURRENT, "server_data", second)


def without_ids(frame: str | bytes) -> str:
    # The RPC library marks its requests since 1.0. Its earlier releases ignore the mark.
    text = str(frame).replace(',"typed_results":true', "")
    return re.sub(r"[0-9a-f]{32}", "<id>", text)


def server_frames(uri: str) -> list[list[str]]:
    """Return what a server sends for each kind of request, and for each kind of data."""
    names = "nothing", "text", "numbers", "nested", "int_keys", "model", "models", "tuple", "bytes"
    commands: list[dict[str, object]] = [
        {"topics": ["server/publish"], "data": {"topics": ["data"], "name": name}} for name in names
    ]
    requests: list[tuple[str, dict[str, object], int]] = [
        ("subscribe", {"topics": ["data"]}, 1),
        ("publish", {"topics": ["data"], "data": 1, "notifier_id": "somebody", "sync": False}, 2),
        *(("publish", command, 2) for command in commands),
        ("unsubscribe", {"topics": ["data", "unknown"]}, 1),
        ("publish", {"topics": ["data"]}, 1),
        ("ping", {}, 1),
    ]
    replies = []
    with connect(uri, proxy=None) as connection:
        for method, arguments, count in requests:
            request = {"method": method, "arguments": arguments, "call_id": "1"}
            connection.send(json.dumps({"request": request}))
            # The reply to a publication and the event may come in any order.
            frames = sorted(without_ids(connection.recv(timeout=10)) for _ in range(count))
            for frame in frames:
                if '"method":"notify"' in frame:
                    connection.send('{"response":{"result":"None","result_type":"str"}}')
            replies.append(frames)
    return replies


def test_server_sends_the_released_bytes(latest_release: str) -> None:
    with running_server(latest_release) as old, running_server(CURRENT) as new:
        assert server_frames(new) == server_frames(old)


def client_frames(python: str) -> list[str]:
    frames: list[str] = []

    def answer(connection: "ServerConnection") -> None:
        for message in connection:
            frames.append(without_ids(message))
            request = json.loads(message)["request"]
            result = "pong" if request["method"] == "_ping_" else True
            reply = {"result": result, "result_type": "bool", "call_id": request["call_id"]}
            connection.send(json.dumps({"response": reply}))

    with serve(answer, "127.0.0.1", 0) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            uri = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/pubsub"
            assert run_client(python, "requests", uri) == {"requests": "sent"}
        finally:
            server.shutdown()
            thread.join()
    return frames


def test_client_sends_the_released_bytes(latest_release: str) -> None:
    expected = client_frames(latest_release)
    assert len(expected) == 7
    assert client_frames(CURRENT) == expected


def broadcasts(python: str, relay: Relay) -> list[str]:
    relay.broadcasts.clear()
    with running_server(python, relay.option) as uri:
        run_client(CURRENT, "events,server_data", uri)
    # The events of one server can overtake each other on their way to the broker.
    # Commands to the server carry its port.
    return sorted(
        without_ids(message) for message in relay.broadcasts if "server/publish" not in message
    )


def test_broadcasts_have_the_released_bytes(latest_release: str, relay: Relay) -> None:
    expected = broadcasts(latest_release, relay)
    assert len(expected) == 15
    assert broadcasts(CURRENT, relay) == expected
