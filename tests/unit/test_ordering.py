"""The ordering rule (property tests) and the instant parsing it stands on."""

from __future__ import annotations

import datetime as dt

import pytest
from hypothesis import given
from hypothesis import strategies as st

from quantdesk_api.ordering import Incoming, Stored, Verdict, decide
from quantdesk_api.timeutil import earliest_instant, is_ahead, iso_utc, order_instant

NOW = dt.datetime(2026, 12, 1, 15, 0, 0, tzinfo=dt.UTC)
ALLOW = dt.timedelta(minutes=10)
instants = st.integers(min_value=-10_000, max_value=10_000).map(lambda m: NOW + dt.timedelta(minutes=m))


def iso(t: dt.datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def doc(identity: str, t: dt.datetime, content: str = "c") -> Incoming:
    return Incoming(identity, f"{identity}:{content}", iso(t), t)


def apply(stored: Stored | None, inc: Incoming, now: dt.datetime = NOW) -> tuple[Stored | None, Verdict]:
    v = decide(inc, stored, now, ALLOW)
    if v in (Verdict.STORE, Verdict.SUPERSEDE):
        return Stored(inc.identity, inc.sha256, inc.instant), v
    return stored, v


@given(st.lists(st.tuples(st.integers(0, 40), instants), max_size=30))
def test_ordering_property_the_stored_instant_never_goes_backwards(seq: list[tuple[int, dt.datetime]]) -> None:
    stored: Stored | None = None
    for ident, t in seq:
        before = stored
        stored, v = apply(stored, doc(f"r{ident}", t))
        if v is Verdict.STORE and before is not None:
            assert stored is not None and stored.instant is not None and before.instant is not None
            assert stored.instant > before.instant
        if stored is not None and stored.instant is not None:
            assert stored.instant <= NOW + ALLOW  # an ahead-of-clock document is never stored


@given(st.lists(instants, min_size=1, max_size=15, unique=True), st.randoms(use_true_random=False))
def test_ordering_property_arrival_order_does_not_change_what_is_kept(times: list[dt.datetime], rnd: object) -> None:
    valid = [t for t in times if t <= NOW + ALLOW]
    docs = [doc(f"r{i}", t) for i, t in enumerate(times)]
    shuffled = list(docs)
    rnd.shuffle(shuffled)  # type: ignore[attr-defined]
    stored: Stored | None = None
    for d in shuffled:
        stored, _ = apply(stored, d)
    if not valid:
        assert stored is None
    else:
        assert stored is not None and stored.instant == max(valid)


@given(instants, st.integers(0, 5))
def test_ordering_property_a_retry_is_a_duplicate_and_writes_nothing(t: dt.datetime, extra: int) -> None:
    if t > NOW + ALLOW:
        return
    d = doc("r1", t)
    stored, first = apply(None, d)
    assert first is Verdict.STORE
    for _ in range(extra + 1):
        again, v = apply(stored, d)
        assert v is Verdict.DUPLICATE and again == stored


@given(instants, instants)
def test_ordering_property_same_identity_other_content_is_never_stored(a: dt.datetime, b: dt.datetime) -> None:
    if a > NOW + ALLOW or b > NOW + ALLOW:
        return
    stored, _ = apply(None, doc("r1", a, "one"))
    after, v = apply(stored, doc("r1", b, "two"))
    assert v is Verdict.CONFLICT and after == stored


@given(instants)
def test_ordering_property_ahead_of_the_clock_is_refused_whatever_is_stored(t: dt.datetime) -> None:
    for stored in (None, Stored("old", "old:c", NOW - dt.timedelta(days=1))):
        v = decide(doc("new", t), stored, NOW, ALLOW)
        assert (v is Verdict.AHEAD) == (t > NOW + ALLOW)


def test_ordering_a_stored_document_beyond_the_allowance_gives_way() -> None:
    far = Stored("x", "x:c", NOW + dt.timedelta(hours=2))
    assert decide(doc("true", NOW), far, NOW, ALLOW) is Verdict.SUPERSEDE
    near = Stored("x", "x:c", NOW + dt.timedelta(minutes=5))
    assert decide(doc("true", NOW), near, NOW, ALLOW) is Verdict.OLDER


def test_ordering_an_unparseable_instant_is_invalid() -> None:
    assert decide(Incoming("r", "r:c", "nope", None), None, NOW, ALLOW) is Verdict.INVALID


# ---- instants ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("2026-12-01T15:00:00Z", NOW),
        ("2026-12-01T15:00:00z", NOW),
        ("2026-12-01T15:00:00+00:00", NOW),
        ("2026-12-01T15:00:00+0000", NOW),
        ("2026-12-01 15:00:00Z", NOW),
        ("2026-12-02T02:00:00+11:00", NOW),
        ("2026-12-01T15:00", NOW),  # no zone: read as UTC, never the server's zone
        ("2026-12-01 15:00:00", NOW),
        ("2026-12-01", dt.datetime(2026, 12, 1, tzinfo=dt.UTC)),
        ("2026-12-01T15:00:00.123456789Z", NOW + dt.timedelta(microseconds=123456)),
    ],
)
def test_order_instant_forms(text: str, want: dt.datetime) -> None:
    assert order_instant(text) == want


@pytest.mark.parametrize(
    "text", ["", "yesterday", "20261201T150000Z", "2026-13-01", "2026-12-01T25:00:00Z", 5, None, "x" * 41]
)
def test_order_instant_refuses_everything_else(text: object) -> None:
    assert order_instant(text) is None


def test_zoneless_values_use_the_widest_zone_for_the_ahead_check_only() -> None:
    assert earliest_instant("2026-12-02T04:00:00") == dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.UTC)
    assert earliest_instant("2026-12-02T04:00:00Z") == dt.datetime(2026, 12, 2, 4, 0, tzinfo=dt.UTC)
    assert not is_ahead("2026-12-01T15:10:00Z", NOW, ALLOW)  # exactly at the allowance
    assert is_ahead("2026-12-01T15:10:01Z", NOW, ALLOW)


def test_iso_utc_always_has_microseconds_and_refuses_naive_times() -> None:
    assert iso_utc(NOW) == "2026-12-01T15:00:00.000000+00:00"
    with pytest.raises(ValueError, match="naive"):
        iso_utc(dt.datetime(2026, 12, 1, 15, 0))
