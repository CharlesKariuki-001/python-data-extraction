import pytest

from src.retry import RetryError, compute_delay, retry


class Flaky:
    """Fails a set number of times, then succeeds. Counts calls."""

    def __init__(self, fail_times, error=ConnectionError("boom")):
        self.fail_times = fail_times
        self.error = error
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        return "ok"


def test_succeeds_first_try_no_retry():
    sleeps = []
    flaky = Flaky(fail_times=0)
    wrapped = retry(max_attempts=3, sleep=sleeps.append)(flaky)
    assert wrapped() == "ok"
    assert flaky.calls == 1
    assert sleeps == []


def test_succeeds_after_two_failures():
    sleeps = []
    flaky = Flaky(fail_times=2)
    wrapped = retry(max_attempts=3, jitter=False, sleep=sleeps.append)(flaky)
    assert wrapped() == "ok"
    assert flaky.calls == 3
    assert len(sleeps) == 2


def test_gives_up_and_raises_retry_error():
    flaky = Flaky(fail_times=99)
    wrapped = retry(max_attempts=3, sleep=lambda s: None)(flaky)
    with pytest.raises(RetryError) as info:
        wrapped()
    assert info.value.attempts == 3
    assert isinstance(info.value.last_exception, ConnectionError)
    assert flaky.calls == 3


def test_does_not_retry_unlisted_exception():
    flaky = Flaky(fail_times=99, error=ValueError("a real bug"))
    wrapped = retry(max_attempts=5, exceptions=(ConnectionError,),
                    sleep=lambda s: None)(flaky)
    with pytest.raises(ValueError):
        wrapped()
    assert flaky.calls == 1


def test_delays_grow_exponentially():
    sleeps = []
    flaky = Flaky(fail_times=99)
    wrapped = retry(max_attempts=4, base_delay=1.0, jitter=False,
                    sleep=sleeps.append)(flaky)
    with pytest.raises(RetryError):
        wrapped()
    assert sleeps == [1.0, 2.0, 4.0]


def test_delay_is_capped_by_max_delay():
    assert compute_delay(10, base_delay=1.0, max_delay=5.0, jitter=False) == 5.0


def test_jitter_stays_within_25_percent():
    for _ in range(200):
        d = compute_delay(2, base_delay=1.0, max_delay=30.0, jitter=True)
        assert 2.0 <= d <= 2.5


def test_max_attempts_below_one_rejected():
    with pytest.raises(ValueError):
        retry(max_attempts=0)