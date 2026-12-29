"""The shared request gateway: token bucket, capped retry/backoff, and the
rule that an order is never queued behind a backlog of data requests.

Every clock and sleep here is a fake: time only "passes" when a test's own
counter says so, so a 240-request burst or a growing backoff never makes this
suite actually wait.
"""
import itertools
import re
import time

import pytest

from spx_noon.gateway import (
    DATA_METHODS,
    GatewayRetryExhausted,
    RequestGateway,
    RetryableRequestError,
    RetryPolicy,
    TokenBucket,
    build,
    default_is_retryable,
)


class _FakeClock:
    """A monotonic clock that only advances when ``sleep`` is told to."""

    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.t += seconds


def _max_per_second_window(timestamps: list[float]) -> float:
    """The most requests that landed inside any rolling 1-second window."""
    times = sorted(timestamps)
    best = 0
    start = 0
    for end in range(len(times)):
        while times[end] - times[start] > 1.0:
            start += 1
        best = max(best, end - start + 1)
    return best


# ---------------------------------------------------------------------------
# Acceptance criterion 1: a burst stays at the configured rate.
# ---------------------------------------------------------------------------

def test_a_burst_of_240_requests_never_exceeds_the_configured_rate():
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=10.0, clock=clock, sleep_fn=clock.sleep)
    landed = []
    for _ in range(240):
        bucket.acquire()
        landed.append(clock.t)
    # 10/s with a 10-token burst: the first 10 are free, the other 230 cost
    # 23s at 10/s, so the whole burst should take about 23s, never less.
    assert clock.t >= 22.9
    # A window straddling the initial burst can see at most burst + one
    # second of steady refill; once the burst has drained, every window
    # holds at the configured rate.
    assert _max_per_second_window(landed) <= 10 + 10 + 1
    assert _max_per_second_window(landed[20:]) <= 11


def test_the_gateway_applies_the_same_rate_to_data_calls_through_a_fake_adapter():
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=10.0, clock=clock, sleep_fn=clock.sleep)
    gateway = RequestGateway(_FakeBroker(), bucket=bucket)
    landed = []
    for _ in range(240):
        gateway.spx_px()
        landed.append(clock.t)
    assert clock.t >= 22.9
    assert _max_per_second_window(landed) <= 10 + 10 + 1
    assert _max_per_second_window(landed[20:]) <= 11


def test_a_single_call_costing_more_than_capacity_waits_instead_of_hanging():
    """A weighted call (``n`` tokens) can legitimately cost more than the
    bucket's own ``capacity`` — e.g. a chain subscription sized by how many
    strikes it fans out to. The bucket must still finish the wait rather
    than loop forever because the refill it is owed can never, by itself,
    reach ``capacity``."""
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=10.0, clock=clock, sleep_fn=clock.sleep)
    waited = bucket.acquire(50.0)  # costs 5x the bucket's own capacity
    assert waited == pytest.approx(4.0)  # (50 - 10 initial tokens) / 10 rate
    assert clock.t == pytest.approx(4.0)
    # The bucket is now fully spent; the very next call must wait again.
    waited_next = bucket.acquire(1.0)
    assert waited_next == pytest.approx(0.1)


def test_a_fractional_burst_below_one_token_does_not_hang_forever():
    """A misconfigured ``gateway_burst`` under 1.0 token must not make the
    very first data call (which needs a whole token) wait forever: the
    bucket's capacity clamp must not be re-applied after an acquire's own
    wait, or the deficit can never close."""
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=0.5, clock=clock, sleep_fn=clock.sleep)
    waited = bucket.acquire(1.0)
    assert waited == pytest.approx(0.05)
    assert clock.t == pytest.approx(0.05)


def test_ensure_options_is_charged_for_its_real_request_fan_out():
    """``ensure_options`` can fan out to roughly a qualify and a subscribe per
    strike per side inside ``ib.py`` — a single gateway call must be charged
    for that fan-out, not a flat one token, or a 120-strike band burns
    through the bucket for the price of one request."""
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=10.0, clock=clock, sleep_fn=clock.sleep)
    broker = _FakeBroker()
    broker.ensure_options = lambda expiry, strikes: None
    gateway = RequestGateway(broker, bucket=bucket)
    gateway.ensure_options("20261229", list(range(60)))  # 60 strikes, 120 tokens
    # 10 tokens free up front, 110 more at 10/s.
    assert clock.t == pytest.approx(11.0)


# ---------------------------------------------------------------------------
# Acceptance criterion 2: capped retries, growing delays, then a clear failure.
# ---------------------------------------------------------------------------

class _ServerError(Exception):
    """A fake adapter's stand-in for an HTTP 500 from the broker."""

    def __init__(self, status_code: int = 500):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}")


class _AlwaysFails:
    def __init__(self, exc_factory=_ServerError):
        self.calls = 0
        self._exc_factory = exc_factory

    def __call__(self):
        self.calls += 1
        raise self._exc_factory()


def test_retries_are_capped_with_growing_delays_then_a_clear_failure():
    delays = []
    retry = RetryPolicy(max_retries=3, base_delay=1.0, max_delay=100.0, jitter=0.0,
                         sleep_fn=delays.append, rand=lambda: 0.0)
    flaky = _AlwaysFails()
    with pytest.raises(GatewayRetryExhausted) as excinfo:
        retry.call(flaky, label="spx_px")
    # One first attempt, then exactly max_retries retries: never forever.
    assert flaky.calls == 4
    assert delays == [1.0, 2.0, 4.0]  # exponential, no jitter
    assert "gave up after 3 retries" in str(excinfo.value)


def test_backoff_delay_grows_and_is_capped_with_jitter_on_top():
    retry = RetryPolicy(max_retries=10, base_delay=1.0, max_delay=5.0, jitter=0.5,
                         sleep_fn=lambda s: None, rand=lambda: 1.0)
    # Pure exponential growth, jitter=0.5 and rand()=1.0 adding half the base
    # on top — until the combined total would cross max_delay, where it's
    # clamped instead: the cap holds even with jitter included.
    delays = [retry.delay_for(a) for a in (1, 2, 3, 4, 5)]
    assert delays == [1.5, 3.0, 5.0, 5.0, 5.0]
    for earlier, later in itertools.pairwise(delays):
        assert later >= earlier
    assert all(delay <= retry.max_delay for delay in delays)


def test_a_fatal_error_is_not_retried():
    """Only server errors / explicit throttles are retryable. Everything else —
    bad input, a safety refusal — is raised immediately, no retry, no wait."""
    retry = RetryPolicy(max_retries=5, sleep_fn=lambda s: pytest.fail("should not sleep"))
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise ValueError("bad strike")

    with pytest.raises(ValueError, match="bad strike"):
        retry.call(boom)
    assert calls["n"] == 1


def test_default_is_retryable_recognizes_5xx_429_and_explicit_throttle_text():
    assert default_is_retryable(_ServerError(500))
    assert default_is_retryable(_ServerError(503))
    assert default_is_retryable(_ServerError(429))
    assert default_is_retryable(RetryableRequestError("throttled"))
    assert default_is_retryable(RuntimeError("rate limit exceeded, try later"))
    assert not default_is_retryable(ValueError("bad strike"))
    assert not default_is_retryable(_ServerError(404))


def test_default_is_retryable_covers_the_full_5xx_range():
    """501 and 507 are server errors too, not just the handful of codes a
    narrow allowlist happened to name."""
    assert default_is_retryable(_ServerError(501))
    assert default_is_retryable(_ServerError(507))
    assert default_is_retryable(_ServerError(599))


def test_a_structured_status_code_overrides_message_text():
    """A fatal, explicitly-coded error (401) must stay fatal even if its
    message happens to contain a marker substring (an account number here) —
    the structured status is authoritative, not overridden by a text scan."""
    exc = _ServerError(401)
    exc.args = ("unauthorized for account 500123",)
    assert not default_is_retryable(exc)


def test_the_gateway_caps_retries_on_a_fake_adapter_that_always_returns_500():
    clock = _FakeClock()
    bucket = TokenBucket(rate=1000.0, clock=clock, sleep_fn=clock.sleep)
    retry = RetryPolicy(max_retries=3, base_delay=0.1, max_delay=1.0, jitter=0.0,
                         sleep_fn=clock.sleep, rand=lambda: 0.0)
    broker = _FakeBroker(fail_spx_px=True)
    gateway = RequestGateway(broker, bucket=bucket, retry=retry)
    with pytest.raises(GatewayRetryExhausted):
        gateway.spx_px()
    assert broker.spx_px_calls == 4  # first attempt + 3 capped retries


def test_every_wait_and_retry_is_logged(caplog):
    import logging
    caplog.set_level(logging.INFO, logger="spx_noon.gateway")
    clock = _FakeClock()
    bucket = TokenBucket(rate=10.0, burst=1.0, clock=clock, sleep_fn=clock.sleep)
    retry = RetryPolicy(max_retries=2, base_delay=0.1, sleep_fn=clock.sleep, rand=lambda: 0.0)
    broker = _FakeBroker(fail_spx_px=True)
    gateway = RequestGateway(broker, bucket=bucket, retry=retry)
    bucket.acquire()  # drain the one-token burst so the next call must wait
    with pytest.raises(GatewayRetryExhausted):
        gateway.spx_px()
    waits = [r for r in caplog.records if "waiting" in r.message]
    retries = [r for r in caplog.records if "retry" in r.message]
    gaveup = [r for r in caplog.records if "giving up" in r.message]
    assert len(waits) >= 1
    assert len(retries) == 2
    assert len(gaveup) == 1


# ---------------------------------------------------------------------------
# Acceptance criterion 3: the same limiter code governs both adapters.
# ---------------------------------------------------------------------------

class _FakeBroker:
    """Stands in for ``IBBroker`` or ``TastyBroker``: same shape, no network."""

    def __init__(self, fail_spx_px: bool = False, account: str = "DU999001"):
        self.spx_px_calls = 0
        self.place_combo_calls = 0
        self.cancel_calls = 0
        self._fail_spx_px = fail_spx_px
        self.account = account

    def spx_px(self):
        self.spx_px_calls += 1
        if self._fail_spx_px:
            raise _ServerError(500)
        return ("px", self.spx_px_calls)

    def option_quotes(self):
        return {}

    def chain_strikes(self, expiry):
        return []

    def place_combo(self, legs, action, qty, limit, account, order_ref=None, tif="DAY"):
        self.place_combo_calls += 1
        return 42

    def cancel(self, handle):
        self.cancel_calls += 1


def test_the_same_gateway_class_governs_an_ib_style_and_a_tasty_style_adapter():
    """Two differently-shaped fake adapters (one named for IBBroker's style,
    one for TastyBroker's) go through one shared bucket: draining it via one
    adapter makes the very next call on the *other* adapter wait."""
    clock = _FakeClock()
    bucket = TokenBucket(rate=1.0, burst=1.0, clock=clock, sleep_fn=clock.sleep)

    class _IBStyleFake(_FakeBroker):
        pass

    class _TastyStyleFake(_FakeBroker):
        pass

    ib_gateway = RequestGateway(_IBStyleFake(), bucket=bucket)
    tasty_gateway = RequestGateway(_TastyStyleFake(), bucket=bucket)
    assert type(ib_gateway) is type(tasty_gateway) is RequestGateway

    ib_gateway.spx_px()          # drains the single token
    before = clock.t
    tasty_gateway.spx_px()       # must wait for the bucket *ib_gateway* drained
    assert clock.t > before


def test_no_limiter_code_lives_inside_ib_py_or_tasty_py():
    """Acceptance criterion 3: the same limiter code runs for both adapters,
    not a copy inside each. ``ib.py``/``tasty.py`` must not import or reimplement
    the gateway's pieces."""
    import spx_noon.ib as ib_mod
    import spx_noon.tasty as tasty_mod

    for mod in (ib_mod, tasty_mod):
        with open(mod.__file__) as fh:
            source = fh.read()
        assert "TokenBucket" not in source
        assert "RetryPolicy" not in source
        assert "RequestGateway" not in source
        assert not re.search(r"\bimport\s+.*gateway\b", source)


def test_runner_wires_both_adapters_through_the_same_gateway_class(monkeypatch, tmp_path):
    """``runner.main`` is where the gateway is wired in: both broker names end
    up wrapped by the same :class:`RequestGateway`."""
    import json

    from spx_noon import runner

    seen = {}

    def _run_session(cfg, broker):
        seen[cfg.broker] = type(broker).__name__
        return 0

    monkeypatch.setattr(runner, "run_session", _run_session)
    monkeypatch.setattr(runner, "_setup_logging", lambda cfg: None)
    for broker in ("ibkr", "tasty"):
        path = tmp_path / f"{broker}.json"
        path.write_text(json.dumps({"broker": broker, "mode": "dry", "base_dir": str(tmp_path)}))
        assert runner.main(["--config", str(path)]) == 0
    assert seen == {"ibkr": "RequestGateway", "tasty": "RequestGateway"}


def test_build_reads_the_rate_and_retry_tunables_from_config():
    from spx_noon.config import Config

    cfg = Config(broker="ibkr", mode="dry", gateway_rate_per_s=5.0, gateway_burst=5.0,
                 gateway_max_retries=2, gateway_base_delay_s=0.25, gateway_max_delay_s=2.0,
                 gateway_jitter=0.0)
    gateway = build(_FakeBroker(), cfg)
    assert gateway._bucket.rate == 5.0
    assert gateway._bucket.capacity == 5.0
    assert gateway._retry.max_retries == 2
    assert gateway._retry.base_delay == 0.25
    assert gateway._retry.max_delay == 2.0


def test_config_rejects_negative_backoff_and_jitter_settings():
    from spx_noon.config import Config

    for bad in ({"gateway_base_delay_s": -0.1}, {"gateway_max_delay_s": -1.0},
                {"gateway_jitter": -0.5}):
        with pytest.raises(ValueError):
            Config(broker="ibkr", mode="dry", **bad).validate()


def test_the_gateway_sleeps_via_the_inner_brokers_own_sleep():
    """``IBBroker.sleep`` pumps ``ib_async``'s event loop; a bare
    ``time.sleep`` during a gateway wait would starve quote and order-status
    processing for however long the wait lasts. The gateway must call
    ``inner.sleep``, not a module-level ``time.sleep``, when it isn't given
    an explicit ``bucket``/``retry`` of its own."""

    class _SleepTrackingBroker(_FakeBroker):
        def __init__(self):
            super().__init__()
            self.slept = []

        def sleep(self, seconds):
            self.slept.append(seconds)

    broker = _SleepTrackingBroker()
    gateway = RequestGateway(broker, rate=10.0, burst=1.0)
    gateway.spx_px()  # drains the one-token burst
    gateway.spx_px()  # must wait for a token via broker.sleep, not time.sleep
    assert broker.slept and broker.slept[0] > 0


# ---------------------------------------------------------------------------
# Acceptance criterion 4: an order is not delayed behind queued data requests.
# ---------------------------------------------------------------------------

def test_order_calls_never_touch_the_data_bucket():
    """``place_combo`` and ``cancel`` are order-path methods: the gateway must
    not even consult the token bucket for them, let alone wait on it."""

    class _ExplodingBucket(TokenBucket):
        def __init__(self):
            super().__init__(rate=1.0)

        def acquire(self, n=1.0, *, label="request"):
            raise AssertionError("order calls must not touch the data bucket")

    gateway = RequestGateway(_FakeBroker(), bucket=_ExplodingBucket())
    assert gateway.place_combo([], "BUY", 1, 1.0, "DU999001") == 42
    gateway.cancel(42)
    assert gateway._inner.place_combo_calls == 1
    assert gateway._inner.cancel_calls == 1


def test_an_order_is_not_delayed_behind_a_backlog_of_queued_data_requests():
    """A real, if small, concurrency check: a backlog of data calls blocked on
    an exhausted bucket must not hold up a concurrent order call."""
    import threading

    bucket = TokenBucket(rate=5.0, burst=1.0)  # real clock/sleep: a genuine wait
    broker = _FakeBroker()
    gateway = RequestGateway(broker, bucket=bucket)
    bucket.acquire()  # drain the burst so every queued data call must really wait

    started = threading.Event()
    release = threading.Event()

    def _queue_data_calls():
        started.set()
        for _ in range(3):
            gateway.spx_px()

    workers = [threading.Thread(target=_queue_data_calls) for _ in range(3)]
    for worker in workers:
        worker.start()
    started.wait(timeout=2)

    t0 = time.monotonic()
    handle = gateway.place_combo([], "BUY", 1, 1.0, "DU999001")
    order_elapsed = time.monotonic() - t0
    release.set()

    assert handle == 42
    assert order_elapsed < 0.05  # nowhere near the data backlog's ~0.4-0.8s wait
    for worker in workers:
        worker.join(timeout=3)
        assert not worker.is_alive()


def test_data_methods_are_exactly_the_market_and_account_data_calls():
    """Pins down the split this module documents: order calls, ticket
    bookkeeping, and connection control are not in ``DATA_METHODS``."""
    assert DATA_METHODS == frozenset((
        "spx_px", "spx_bars_15m", "chain_strikes", "ensure_options", "option_quotes",
        "spx_hours", "pin_options", "managed_accounts", "net_liquidation",
    ))
    for order_method in ("place_combo", "cancel", "order_state", "own_open_orders",
                          "approve_ticket", "finish_ticket", "preview_combo",
                          "connect", "disconnect", "ensure_connected", "now", "sleep"):
        assert order_method not in DATA_METHODS


def test_sim_broker_is_not_wrapped_by_the_gateway():
    """``SimBroker`` makes no network call; ``run_session`` tests pass it in
    directly and must keep working unthrottled."""
    from spx_noon.broker import SimBroker

    assert not isinstance(SimBroker.__new__(SimBroker), RequestGateway)
