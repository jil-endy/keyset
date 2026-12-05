from app.ratelimit import LoginLimiter


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_blocks_after_max_failures_then_recovers():
    clock = FakeClock()
    limiter = LoginLimiter(max_failures=3, window=60, clock=clock)
    for _ in range(3):
        assert limiter.retry_after("k") == 0
        limiter.record_failure("k")
    assert limiter.retry_after("k") > 0
    clock.now += 61
    assert limiter.retry_after("k") == 0


def test_reset_clears_failures():
    limiter = LoginLimiter(max_failures=1, window=60, clock=FakeClock())
    limiter.record_failure("k")
    assert limiter.retry_after("k") > 0
    limiter.reset("k")
    assert limiter.retry_after("k") == 0


def test_any_blocked_key_blocks():
    limiter = LoginLimiter(max_failures=1, window=60, clock=FakeClock())
    limiter.record_failure("ip:1.2.3.4")
    assert limiter.retry_after("email:new@example.com", "ip:1.2.3.4") > 0
