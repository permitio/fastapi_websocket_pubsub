"""How long the client waits before it connects again. No test here waits or connects."""

from dataclasses import dataclass, replace
from itertools import cycle, islice
from random import Random
from typing import TYPE_CHECKING

import pytest

from fastapi_websocket_pubsub.pub_sub_client import _Backoff

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(frozen=True)
class End:
    """How a connection, or an attempt, ended. By default no connection opened."""

    lasted: float = 0
    code: int | None = None
    answered: bool = False
    closed: bool = False
    handshake_refused: bool = False


NO_ANSWER = End()
CLOSED_BEFORE_THE_ANSWER = End(lasted=0.2, code=1006, closed=True)
REFUSED_HANDSHAKE = End(handshake_refused=True)
LOST = End(lasted=0.2, code=1006, answered=True, closed=True)
FAILED_CALLBACK = End(lasted=0.2, code=1011, answered=True)
REPLACED = End(lasted=5, code=1012, answered=True, closed=True)
REFUSALS = [
    End(lasted=0.2, code=1008, answered=True, closed=True),
    End(lasted=0.2, code=1013, answered=True, closed=True),
    End(lasted=0.2, code=1008, closed=True),
    End(lasted=0.2, code=1013, closed=True),
    REFUSED_HANDSHAKE,
]


def wait_after(backoff: _Backoff, end: End) -> float:
    return backoff.next_wait(
        end.lasted,
        end.code,
        answered=end.answered,
        closed=end.closed,
        handshake_refused=end.handshake_refused,
    )


def waits_after(ends: "Iterable[End]") -> list[float]:
    backoff = _Backoff()
    return [wait_after(backoff, end) for end in ends]


@pytest.fixture(autouse=True)
def drawn(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, float]]:
    """Make every random wait the longest one, and list the ranges they are drawn from."""
    ranges: list[tuple[float, float]] = []

    def longest_of(shortest: float, longest: float) -> float:
        ranges.append((shortest, longest))
        return longest

    monkeypatch.setattr("random.uniform", longest_of)
    return ranges


@pytest.mark.parametrize(
    "ends",
    [
        [LOST],
        [FAILED_CALLBACK],
        [replace(LOST, lasted=30)],
        [replace(LOST, code=1011)],
        [replace(LOST, code=None)],
        # Whatever ended them, they are connections that ended early.
        [LOST, FAILED_CALLBACK, replace(LOST, lasted=30, code=1011), replace(LOST, code=None)],
    ],
)
def test_a_client_that_lost_its_connection_waits_ten_seconds_at_most(ends: list[End]) -> None:
    assert waits_after(islice(cycle(ends), 25)) == [1, 2, 4, 8] + [10] * 21


@pytest.mark.parametrize(
    "ends",
    [
        [NO_ANSWER],
        [CLOSED_BEFORE_THE_ANSWER],
        # An orderly close starts the waits again only if the topics were accepted.
        [replace(REPLACED, answered=False)],
        [NO_ANSWER, CLOSED_BEFORE_THE_ANSWER],
    ],
)
def test_a_client_without_an_answer_waits_ten_seconds_at_most(ends: list[End]) -> None:
    assert waits_after(islice(cycle(ends), 8)) == [1, 2, 4, 8, 10, 10, 10, 10]


def test_each_kind_of_failure_has_its_own_count() -> None:
    ends = [LOST] * 6 + [NO_ANSWER] * 3 + [LOST, NO_ANSWER]
    assert waits_after(ends) == [1, 2, 4, 8, 10, 10, 1, 2, 4, 10, 1]
    # The server answered, so the attempts of the outage are forgotten.
    ends = [NO_ANSWER] * 6 + [LOST, LOST, NO_ANSWER]
    assert waits_after(ends) == [1, 2, 4, 8, 10, 10, 1, 2, 1]


@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_refused_client_waits_thirty_seconds_at_most(refusal: End) -> None:
    assert waits_after([refusal] * 8) == [1, 2, 4, 8, 16, 30, 30, 30]


@pytest.mark.parametrize("refusal", REFUSALS)
def test_other_limits_end_the_same_growth(refusal: End) -> None:
    backoff = _Backoff(max_wait=20, max_refusal_wait=7.5)
    assert [wait_after(backoff, LOST) for _ in range(7)] == [1, 2, 4, 8, 16, 20, 20]
    assert [wait_after(backoff, NO_ANSWER) for _ in range(7)] == [1, 2, 4, 8, 16, 20, 20]
    assert wait_after(backoff, refusal) == 7.5


@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_refusal_counts_the_failures_of_both_kinds(refusal: End) -> None:
    assert waits_after([LOST, LOST, NO_ANSWER, refusal])[-1] == 8
    assert waits_after([NO_ANSWER, NO_ANSWER, refusal])[-1] == 4
    assert waits_after([LOST, LOST, refusal])[-1] == 4


@pytest.mark.parametrize("code", [1008, 1013])
def test_a_refusal_after_a_minute_still_has_a_wait(code: int) -> None:
    refusal = End(lasted=60, code=code, answered=True, closed=True)
    assert waits_after([LOST] * 3 + [refusal, refusal]) == [1, 2, 4, 1, 1]


@pytest.mark.parametrize("code", [1000, 1001, 1012])
def test_a_server_that_is_replaced_starts_the_waits_again(code: int) -> None:
    replaced = replace(REPLACED, code=code)
    waits = [1, 2, 4, 8, 10, 10]
    assert waits_after([LOST] * 6 + [replaced, LOST]) == [*waits, 1, 2]
    assert waits_after([LOST] * 6 + [replace(replaced, lasted=4.9)]) == [*waits, 10]


def test_a_connection_of_a_minute_starts_both_counts_again() -> None:
    before = [LOST] * 6 + [NO_ANSWER] * 3
    waits = [1, 2, 4, 8, 10, 10, 1, 2, 4]
    settled = replace(LOST, lasted=60)
    assert waits_after([*before, settled, NO_ANSWER, LOST]) == [*waits, 0, 1, 1]
    # An error of the client itself has a wait, and is the first of the next failures.
    failed = replace(FAILED_CALLBACK, lasted=60)
    assert waits_after([*before, failed, NO_ANSWER, LOST]) == [*waits, 1, 1, 2]


@pytest.mark.parametrize(
    ("ends", "expected"),
    [
        # It accepts each client and drops it.
        ([LOST] * 20, [1, 2, 4, 8] + [10] * 16),
        # It drops each client before it answers.
        ([CLOSED_BEFORE_THE_ANSWER] * 20, [1, 2, 4, 8] + [10] * 16),
        ([REFUSED_HANDSHAKE] * 20, [1, 2, 4, 8, 16] + [30] * 15),
        # It does both in turns. The attempts between do not make the client come back sooner.
        ([LOST, NO_ANSWER] * 10, [1, 1, 2, 1, 4, 1, 8, 1] + [10, 1] * 6),
        # It closes each connection in order after 5 seconds.
        ([REPLACED] * 20, [1] * 20),
    ],
)
def test_a_server_that_fails_for_ever_is_not_asked_in_a_tight_loop(
    ends: list[End], expected: list[float]
) -> None:
    assert waits_after(ends) == expected


def test_every_wait_is_within_the_limit_of_its_kind(drawn: list[tuple[float, float]]) -> None:
    order = Random(0)  # noqa: S311 - the order of a test, not a secret.
    longest = {"lost": 0.0, "no answer": 0.0, "refused": 0.0}
    backoff = _Backoff()
    for _ in range(20_000):
        end = End(
            lasted=order.choice([0.2, 4.9, 5, 59.9, 60, 3600]),
            code=order.choice([None, 1000, 1001, 1006, 1008, 1011, 1012, 1013]),
            answered=order.choice([True, False]),
            closed=order.choice([True, False]),
        )
        end = order.choice([end, end, NO_ANSWER, REFUSED_HANDSHAKE])
        refused = end.handshake_refused or end.code in {1008, 1013}
        drawn.clear()
        wait = wait_after(backoff, end)
        if end.lasted >= 60 and end.closed and not refused:
            assert wait == 0
            continue
        assert wait >= 1
        assert drawn == [(0.1, wait)]
        kind = "refused" if refused else "lost" if end.answered else "no answer"
        longest[kind] = max(longest[kind], wait)
    assert longest == {"lost": 10, "no answer": 10, "refused": 30}
