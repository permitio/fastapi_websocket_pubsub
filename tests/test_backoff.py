"""How long the client waits before it connects again. No test here waits or connects."""

from collections import Counter
from dataclasses import dataclass, replace
from itertools import cycle, islice
from random import Random
from typing import TYPE_CHECKING

import pytest

from fastapi_websocket_pubsub.pub_sub_client import SETTLED_SECONDS, _Backoff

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
    took: float = 0


JUST_SHORT = SETTLED_SECONDS - 0.1
NO_ANSWER = End()
CLOSED_BEFORE_THE_ANSWER = End(lasted=0.2, code=1006, closed=True)
REFUSED_HANDSHAKE = End(handshake_refused=True)
LOST = End(lasted=0.2, code=1006, answered=True, closed=True)
LOST_LATER = replace(LOST, lasted=SETTLED_SECONDS)
# The client gives 0 seconds for it, however long the callback took.
FAILED_CALLBACK = End(code=1011, answered=True)
UNREADABLE_MESSAGE = End(lasted=0.2, code=1007, answered=True)
REFUSALS = [
    End(lasted=0.2, code=1008, answered=True, closed=True),
    End(lasted=0.2, code=1013, answered=True, closed=True),
    End(lasted=0.2, code=1008, closed=True),
    End(lasted=0.2, code=1013, closed=True),
    REFUSED_HANDSHAKE,
]
FAILURES = [
    NO_ANSWER,
    CLOSED_BEFORE_THE_ANSWER,
    FAILED_CALLBACK,
    UNREADABLE_MESSAGE,
    *REFUSALS,
]


def wait_after(backoff: _Backoff, end: End) -> float:
    return backoff.next_wait(
        end.lasted,
        end.code,
        answered=end.answered,
        closed=end.closed,
        handshake_refused=end.handshake_refused,
        took=end.took,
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


@pytest.mark.parametrize("lasted", [0, 0.2, JUST_SHORT, SETTLED_SECONDS, 3600])
@pytest.mark.parametrize("code", [None, 1000, 1001, 1006, 1011, 1012])
def test_there_is_no_wait_after_a_served_connection(lasted: float, code: int | None) -> None:
    served = End(lasted=lasted, code=code, answered=True, closed=True)
    assert waits_after([served]) == [0]
    for failure in FAILURES:
        assert waits_after([failure] * 6 + [served])[-1] == 0


@pytest.mark.parametrize(
    "ends",
    [
        [LOST],
        [replace(LOST, lasted=JUST_SHORT)],
        [replace(LOST, code=1012)],
        # Whatever closed them, they are short ones in a row.
        [LOST, replace(LOST, lasted=JUST_SHORT, code=1011), replace(LOST, code=None)],
    ],
)
def test_short_connections_in_a_row_wait_one_second_at_most(
    ends: list[End], drawn: list[tuple[float, float]]
) -> None:
    assert waits_after(islice(cycle(ends), 25)) == [0] + [1] * 24
    assert drawn == [(0.1, 1)] * 24


def test_a_longer_connection_ends_the_row_of_short_ones() -> None:
    assert waits_after([LOST_LATER] * 3) == [0, 0, 0]
    assert waits_after([LOST, LOST, LOST_LATER, LOST, LOST]) == [0, 1, 0, 0, 1]


@pytest.mark.parametrize(("apart", "waits"), [(3, [0] + [1] * 9), (10, [0] * 10), (30, [0] * 10)])
def test_only_losses_within_seconds_of_each_other_have_a_wait(
    apart: float, waits: list[float], drawn: list[tuple[float, float]]
) -> None:
    # As while the servers behind one address are replaced one after the other.
    assert waits_after([replace(LOST, lasted=apart)] * 10) == waits
    assert drawn == [(0.1, 1)] * waits.count(1)


@pytest.mark.parametrize("failure", FAILURES)
def test_failures_do_not_end_the_row_of_short_ones(failure: End) -> None:
    assert waits_after([LOST, failure, failure, LOST]) == [0, 1, 2, 1]


@pytest.mark.parametrize(
    "ends",
    [
        [NO_ANSWER],
        [CLOSED_BEFORE_THE_ANSWER],
        # Without accepted topics, an orderly close is no end of a served connection.
        [replace(CLOSED_BEFORE_THE_ANSWER, code=1012)],
        [NO_ANSWER, CLOSED_BEFORE_THE_ANSWER],
    ],
)
def test_a_client_without_an_answer_waits_ten_seconds_at_most(ends: list[End]) -> None:
    waits = [1, 2, 4, 8, 10, 10, 10, 10]
    outage = list(islice(cycle(ends), 8))
    assert waits_after(outage) == waits
    # Each outage starts anew once the server served the client.
    assert waits_after([*outage, LOST, *outage, LOST_LATER, *outage]) == [
        *waits,
        0,
        *waits,
        0,
        *waits,
    ]


@pytest.mark.parametrize("failure", FAILURES)
def test_the_waits_go_on_after_a_day_of_failures(failure: End) -> None:
    backoff = _Backoff(max_wait=7.5, max_refusal_wait=7.5)
    assert [wait_after(backoff, failure) for _ in range(10_000)][3:] == [7.5] * 9_997


def test_a_long_wait_for_the_answer_does_not_start_the_waits_anew() -> None:
    # Only a connection that the server answered does, however long it kept the client waiting.
    unanswered = End(lasted=120, code=1011, closed=True)
    assert waits_after([unanswered] * 6) == [1, 2, 4, 8, 10, 10]
    refused_late = End(lasted=120, code=1008, closed=True)
    assert waits_after([refused_late] * 5) == [1, 2, 4, 5, 5]


@pytest.mark.parametrize("failed", [FAILED_CALLBACK, UNREADABLE_MESSAGE])
def test_errors_of_the_client_wait_ten_seconds_at_most(failed: End) -> None:
    assert waits_after([failed] * 7) == [1, 2, 4, 8, 10, 10, 10]
    assert waits_after([failed] * 3 + [LOST, failed]) == [1, 2, 4, 0, 1]


@pytest.mark.parametrize("lasted", [SETTLED_SECONDS, 3600])
@pytest.mark.parametrize("code", [1007, 1008])
def test_an_error_after_a_longer_connection_is_a_first_one(code: int, lasted: float) -> None:
    later = replace(UNREADABLE_MESSAGE, lasted=lasted, code=code)
    assert waits_after([later] * 3) == [1, 1, 1]
    assert waits_after([NO_ANSWER, UNREADABLE_MESSAGE, UNREADABLE_MESSAGE, later]) == [1, 1, 2, 1]
    # An attempt without an answer after it is a first one too.
    assert waits_after([NO_ANSWER, NO_ANSWER, later, NO_ANSWER]) == [1, 2, 1, 1]


def test_errors_of_the_client_and_missing_answers_have_their_own_counts() -> None:
    ends = [FAILED_CALLBACK] * 3 + [NO_ANSWER] * 3 + [FAILED_CALLBACK, NO_ANSWER]
    assert waits_after(ends) == [1, 2, 4, 1, 2, 4, 8, 1]


@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_refused_client_waits_five_seconds_at_most(refusal: End) -> None:
    assert waits_after([refusal] * 8) == [1, 2, 4, 5, 5, 5, 5, 5]


def test_the_time_that_a_refused_handshake_took_is_part_of_the_wait() -> None:
    waits = {
        took: waits_after([replace(REFUSED_HANDSHAKE, took=took)] * 5) for took in (0.5, 3, 5, 60)
    }
    # However long it took, a wait of up to 1 second stays.
    assert waits == {
        0.5: [1, 1.5, 3.5, 4.5, 4.5],
        3: [1, 1, 1, 2, 2],
        5: [1, 1, 1, 1, 1],
        60: [1, 1, 1, 1, 1],
    }


@pytest.mark.parametrize("end", [end for end in FAILURES if end != REFUSED_HANDSHAKE])
def test_the_time_that_another_attempt_took_does_not_count(end: End) -> None:
    assert waits_after([replace(end, took=60)] * 5) == waits_after([end] * 5)


@pytest.mark.parametrize("refusals", [1, 2, 3, 4])
def test_clients_whose_refusal_was_held_do_not_come_back_together(
    monkeypatch: pytest.MonkeyPatch, refusals: int
) -> None:
    monkeypatch.setattr("random.uniform", Random(0).uniform)  # noqa: S311 - not a secret.
    held = [replace(REFUSED_HANDSHAKE, took=5)] * refusals
    waits = [waits_after(held)[-1] for _ in range(1000)]
    # About 100 of them come back in each tenth of the second.
    tenths = Counter(int(wait * 10) for wait in waits)
    assert max(waits) <= 1
    assert all(tenths[tenth] > 50 for tenth in range(1, 10))
    assert max(tenths.values()) < 150


@pytest.mark.parametrize("refusal", REFUSALS)
def test_other_limits_end_the_same_growth(refusal: End) -> None:
    backoff = _Backoff(max_wait=20, max_refusal_wait=7.5)
    assert [wait_after(backoff, FAILED_CALLBACK) for _ in range(7)] == [1, 2, 4, 8, 16, 20, 20]
    assert [wait_after(backoff, NO_ANSWER) for _ in range(7)] == [1, 2, 4, 8, 16, 20, 20]
    assert wait_after(backoff, refusal) == 7.5


@pytest.mark.parametrize("refusal", REFUSALS)
def test_a_refusal_counts_the_failures_of_both_kinds(refusal: End) -> None:
    assert waits_after([FAILED_CALLBACK, NO_ANSWER, refusal])[-1] == 4
    assert waits_after([FAILED_CALLBACK, FAILED_CALLBACK, refusal])[-1] == 4
    assert waits_after([NO_ANSWER, NO_ANSWER, refusal])[-1] == 4
    # None from before the server served the client, and not the served connections.
    assert waits_after([refusal] * 4 + [LOST, LOST, refusal, refusal])[-2:] == [1, 2]


@pytest.mark.parametrize("lasted", [SETTLED_SECONDS, 100])
@pytest.mark.parametrize("code", [1008, 1013])
def test_a_refusal_after_a_longer_connection_is_an_ordinary_close(code: int, lasted: float) -> None:
    later = End(lasted=lasted, code=code, answered=True, closed=True)
    assert waits_after([later] * 3) == [0, 0, 0]
    assert waits_after([FAILED_CALLBACK, NO_ANSWER, later, NO_ANSWER]) == [1, 1, 0, 1]
    # The next ones have the usual waits, if they come soon after the client connected.
    soon = replace(later, lasted=JUST_SHORT)
    assert waits_after([later, soon, soon, soon, soon]) == [0, 1, 2, 4, 5]


def test_a_token_that_expires_on_an_open_connection_is_refused_with_the_usual_waits() -> None:
    expired = End(lasted=3600, code=1008, answered=True, closed=True)
    assert waits_after([expired] + [REFUSED_HANDSHAKE] * 5) == [0, 1, 2, 4, 5, 5]
    # Without a connection that worked in between, there is a wait each time.
    assert waits_after([replace(expired, answered=False)] * 5) == [1, 2, 4, 5, 5]
    failed = replace(FAILED_CALLBACK, code=1008)
    assert waits_after([failed] * 5) == [1, 2, 4, 5, 5]


@pytest.mark.parametrize(
    ("ends", "expected"),
    [
        # It accepts each client and drops it.
        ([LOST] * 20, [0] + [1] * 19),
        # It drops each client before it answers.
        ([CLOSED_BEFORE_THE_ANSWER] * 20, [1, 2, 4, 8] + [10] * 16),
        ([REFUSED_HANDSHAKE] * 20, [1, 2, 4] + [5] * 17),
        # It does both in turns.
        ([LOST, NO_ANSWER] * 10, [0] + [1] * 19),
        # A connect callback of the client fails each time, or every second time.
        ([FAILED_CALLBACK] * 20, [1, 2, 4, 8] + [10] * 16),
        ([LOST, FAILED_CALLBACK] * 10, [0] + [1] * 19),
    ],
)
def test_a_server_that_fails_for_ever_is_not_asked_in_a_tight_loop(
    ends: list[End], expected: list[float]
) -> None:
    assert waits_after(ends) == expected


def test_every_wait_is_within_the_limit_of_its_kind(drawn: list[tuple[float, float]]) -> None:
    order = Random(0)  # noqa: S311 - the order of a test, not a secret.
    longest = {"served": 0.0, "own error": 0.0, "no answer": 0.0, "refused": 0.0}
    backoff = _Backoff(max_refusal_wait=30)
    for _ in range(20_000):
        end = End(
            lasted=order.choice([0.2, JUST_SHORT, SETTLED_SECONDS, 3600]),
            code=order.choice([None, 1000, 1001, 1006, 1008, 1011, 1012, 1013]),
            answered=order.choice([True, False]),
            closed=order.choice([True, False]),
        )
        end = order.choice([end, NO_ANSWER, REFUSED_HANDSHAKE, FAILED_CALLBACK])
        drawn.clear()
        wait = wait_after(backoff, end)
        refused = end.handshake_refused or end.code in {1008, 1013}
        if refused and not (end.answered and end.closed and end.lasted >= SETTLED_SECONDS):
            kind = "refused"
        elif not end.answered:
            kind = "no answer"
        else:
            kind = "served" if end.closed else "own error"
        longest[kind] = max(longest[kind], wait)
        if wait == 0:
            assert kind == "served"
        else:
            assert wait >= 1
            assert drawn == [(0.1, wait)]
    assert longest == {"served": 1, "own error": 10, "no answer": 10, "refused": 30}
