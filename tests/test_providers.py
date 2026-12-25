from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pr_sweep import providers
from pr_sweep.errors import Failed

CUTOFF = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
WINDOW = SimpleNamespace(review_max_age_days=7)


def reader(date, calls):
    def read():
        calls.append(date)
        return date

    return read


def test_stale_skip_without_a_cutoff_never_reads_the_date():
    calls = []

    assert providers.stale_skip(WINDOW, None, reader(CUTOFF - timedelta(days=400), calls)) is None
    assert calls == []


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(seconds=1), None),
        (timedelta(0), None),
        (timedelta(seconds=-1), "older than 7 days"),
        (timedelta(days=-30), "older than 7 days"),
    ],
    ids=["younger", "exactly at the cutoff", "a second older", "a month older"],
)
def test_stale_skip_names_the_window_only_when_the_date_is_before_the_cutoff(age, expected):
    calls = []

    assert providers.stale_skip(WINDOW, CUTOFF, reader(CUTOFF + age, calls)) == expected
    assert len(calls) == 1


def test_stale_skip_names_the_configured_number_of_days():
    assert (
        providers.stale_skip(SimpleNamespace(review_max_age_days=30), CUTOFF, lambda: CUTOFF - timedelta(days=1))
        == "older than 30 days"
    )


def test_stale_skip_lets_a_bad_date_fail():
    def read():
        return providers.moment({"date": "2026-12-10T10:00:00"}, "date")

    with pytest.raises(Failed, match="no timezone"):
        providers.stale_skip(WINDOW, CUTOFF, read)


def test_summary_keeps_a_text_of_exactly_the_width_and_cuts_a_longer_one_to_it():
    assert providers.summary("x" * 10, 10) == "x" * 10
    assert providers.summary("x" * 11, 10) == "x" * 7 + "..."
