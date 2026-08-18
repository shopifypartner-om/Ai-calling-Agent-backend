# Rate limiting — per-endpoint sliding window + per-phone dial cooldown.
from rate_limit import SlidingWindowLimiter, PhoneCooldown


def test_sliding_window_caps_requests():
    lim = SlidingWindowLimiter(max_requests=3, window_seconds=60)
    # Use a controlled clock so the test is deterministic
    t = 1000.0
    assert [lim.allow("ip", now=t) for _ in range(5)] == [True, True, True, False, False]


def test_sliding_window_recovers_after_window():
    lim = SlidingWindowLimiter(max_requests=2, window_seconds=10)
    assert lim.allow("k", now=0.0) is True
    assert lim.allow("k", now=1.0) is True
    assert lim.allow("k", now=2.0) is False          # over cap inside window
    assert lim.allow("k", now=15.0) is True          # window has passed


def test_sliding_window_separate_keys():
    lim = SlidingWindowLimiter(max_requests=1, window_seconds=60)
    assert lim.allow("a", now=0.0) is True
    assert lim.allow("b", now=0.0) is True            # different key, not blocked
    assert lim.allow("a", now=0.0) is False


def test_phone_cooldown_blocks_redial():
    cd = PhoneCooldown(cooldown_seconds=300)
    assert cd.try_reserve("+9199", now=0.0) is True
    assert cd.try_reserve("+9199", now=10.0) is False       # within cooldown
    assert cd.try_reserve("+9199", now=301.0) is True       # cooldown passed


def test_phone_cooldown_independent_numbers():
    cd = PhoneCooldown(cooldown_seconds=300)
    assert cd.try_reserve("+9199", now=0.0) is True
    assert cd.try_reserve("+9188", now=0.0) is True          # different number


def test_phone_cooldown_clear_and_empty():
    cd = PhoneCooldown(cooldown_seconds=300)
    cd.try_reserve("+9199", now=0.0)
    cd.clear("+9199")
    assert cd.try_reserve("+9199", now=1.0) is True          # cleared → immediately dialable
    assert cd.try_reserve("", now=0.0) is True               # empty phone never blocked
