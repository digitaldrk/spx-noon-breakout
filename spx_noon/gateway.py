"""The one request gateway both ``IBBroker`` and ``TastyBroker`` sit below.

Market-data calls (``spx_px``, ``option_quotes``, ``chain_strikes``, ...) share
a token bucket at about :data:`Config.gateway_rate_per_s` requests/sec, so a
burst at signal time cannot fire faster than the broker will accept. A server
error or explicit throttle on one of those calls gets exponential backoff with
jitter, up to a capped retry count and a capped delay — never forever; past
the cap the caller gets :class:`GatewayRetryExhausted` instead.

Order calls (``place_combo``, ``cancel``, ``order_state``, ``own_open_orders``,
``approve_ticket``, ``finish_ticket``, ``preview_combo``) are not "requests" in
this sense: :mod:`spx_noon.guard`'s ``OrderGuard`` already rate-limits them, and
they must never sit behind a backlog of quote requests. :class:`RequestGateway`
passes them straight through to the wrapped broker, untouched.

``RequestGateway`` wraps whatever :class:`spx_noon.broker.Broker` it is given
without subclassing it, so the exact same class governs an ``IBBroker`` and a
``TastyBroker`` with no limiter code of its own inside ``ib.py`` or ``tasty.py``.
``SimBroker`` makes no network call and is never wrapped.
"""
from __future__ import annotations

import logging
import random
import threading
import time

log = logging.getLogger("spx_noon.gateway")

#: Broker methods that fetch market/account data. These share the token bucket
#: and the retry/backoff policy. Everything else a broker exposes — orders,
#: ticket bookkeeping, connection control — passes through ``RequestGateway``
#: unchanged.
DATA_METHODS = frozenset((
    "spx_px", "spx_bars_15m", "chain_strikes", "ensure_options", "option_quotes",
    "spx_hours", "pin_options", "managed_accounts", "net_liquidation",
))


class GatewayRetryExhausted(RuntimeError):
    """A data request kept failing past the retry cap. Raised instead of
    retrying forever."""


class RetryableRequestError(Exception):
    """Raise this from a broker adapter (or a test fake) to tell the gateway a
    failure is a server error or an explicit throttle and is worth a capped
    retry. Anything :func:`default_is_retryable` does not recognize is treated
    as fatal and re-raised immediately, with no retry."""


def default_is_retryable(exc: BaseException) -> bool:
    """A server error (5xx) or an explicit throttle (429 / 408). Everything
    else — bad input, auth failure, a safety refusal — is fatal and must not
    be retried.

    A structured status code, once present and numeric, is authoritative: it
    decides retryability by itself, with no text fallback. Without this, a
    fatal, explicitly-coded error (e.g. 401) whose message happens to contain
    a digit sequence matching one of the text markers below (an account
    number, a strike) would be misclassified as retryable.
    """
    if isinstance(exc, RetryableRequestError):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "code", None)
    if status is not None:
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = None
        if code is not None:
            return code in (408, 429) or 500 <= code <= 599
    text = str(exc).lower()
    return any(marker in text for marker in (
        "rate limit", "too many requests", "throttle", "server error",
        "503", "502", "500",
    ))


class TokenBucket:
    """About ``rate`` requests/sec, refilled continuously, holding at most
    ``burst`` tokens (``burst`` defaults to ``rate``, i.e. at most one second
    of burst before throttling kicks in).

    ``clock`` and ``sleep_fn`` are injectable so a test can fire a burst of
    requests through the bucket without actually sleeping through it.
    """

    def __init__(self, rate: float, burst: float | None = None, *,
                 clock=time.monotonic, sleep_fn=time.sleep):
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = float(rate)
        self.capacity = float(burst) if burst is not None else self.rate
        if self.capacity <= 0:
            raise ValueError("burst must be positive")
        self._clock = clock
        self._sleep = sleep_fn
        self._tokens = self.capacity
        self._updated = clock()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        if elapsed:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now

    #: A deficit this small is float noise, not a real shortfall.
    _EPS = 1e-9

    def acquire(self, n: float = 1.0, *, label: str = "request") -> float:
        """Block (via ``sleep_fn``) until ``n`` tokens are free, then spend
        them. Returns the number of seconds waited, logging every wait.

        ``n`` may exceed ``capacity`` (a single call can cost more than the
        bucket can ever hold, e.g. a chain subscription sized by how many
        strikes it fans out to). The wait needed to *earn* ``n`` tokens from
        the current level is computed once, up front, rather than by polling
        ``_refill_locked`` (which clamps to ``capacity`` and would never
        see the request as satisfied once ``n > capacity``, waiting forever).
        """
        with self._lock:
            self._refill_locked()
            waited = 0.0
            if self._tokens < n - self._EPS:
                waited = (n - self._tokens) / self.rate
                log.info("gateway: waiting %.3fs for a token before %s", waited, label)
                self._sleep(waited)
                # The wait above was sized to earn exactly ``n`` tokens from
                # the pre-wait level; set that directly rather than re-running
                # ``_refill_locked`` (whose capacity clamp would discard the
                # portion of this earned balance above ``capacity``).
                self._tokens = n
                self._updated = self._clock()
            self._tokens -= n
            return waited


class RetryPolicy:
    """Exponential backoff with jitter, a capped retry count, and a capped
    delay — never retries forever. Past ``max_retries`` the last error is
    wrapped in :class:`GatewayRetryExhausted` and raised."""

    def __init__(self, max_retries: int = 5, base_delay: float = 0.5, max_delay: float = 20.0,
                 jitter: float = 0.5, *, sleep_fn=time.sleep, rand=random.random,
                 is_retryable=default_is_retryable):
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self.max_retries = int(max_retries)
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.jitter = float(jitter)
        self._sleep = sleep_fn
        self._rand = rand
        self.is_retryable = is_retryable

    def delay_for(self, attempt: int) -> float:
        """``attempt`` 1 is the first retry. Doubles each time, with up to
        ``jitter`` of extra random delay on top so many callers backing off at
        once don't retry in lockstep — but the result never exceeds
        ``max_delay``, jitter included: the delay is capped, full stop."""
        base = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        jittered = base + self._rand() * self.jitter * base
        return min(self.max_delay, jittered)

    def call(self, fn, *, label: str = "request"):
        attempt = 0
        while True:
            try:
                return fn()
            except Exception as exc:
                if not self.is_retryable(exc):
                    raise
                attempt += 1
                if attempt > self.max_retries:
                    log.warning("%s: giving up after %d retries: %s", label, attempt - 1, exc)
                    raise GatewayRetryExhausted(
                        f"{label}: gave up after {attempt - 1} retries: {exc}") from exc
                delay = self.delay_for(attempt)
                log.warning("%s: retry %d/%d after %s (%.2fs backoff)",
                            label, attempt, self.max_retries, exc.__class__.__name__, delay)
                self._sleep(delay)


def _ensure_options_cost(args: tuple, kwargs: dict) -> float:
    """``ensure_options(expiry, strikes)`` can fan out to roughly a contract
    qualification and a subscription per strike per side — ``ib.py``'s own
    loop is ``for strike in strikes: for right in ("C", "P")`` — so one call
    can cost the broker as many real requests as a whole burst. Charge the
    bucket for that fan-out instead of a flat one token, so it still caps the
    real request rate instead of only the number of gateway calls."""
    strikes = kwargs.get("strikes")
    if strikes is None and len(args) >= 2:
        strikes = args[1]
    try:
        count = len(strikes)
    except TypeError:
        return 1.0
    return max(1.0, 2.0 * count)


#: Per-call token cost for a :data:`DATA_METHODS` entry whose one call can
#: fan out to many real broker requests. Anything not listed here costs the
#: default one token.
DATA_METHOD_COST = {
    "ensure_options": _ensure_options_cost,
}


class RequestGateway:
    """Wraps a concrete broker (``IBBroker``, ``TastyBroker``, or any other
    :class:`spx_noon.broker.Broker`) so its data calls share one token bucket
    and retry policy. Everything that is not in :data:`DATA_METHODS` —
    including every order call — passes straight through to ``inner``,
    unqueued and untouched.

    Waits and backoffs sleep via ``inner.sleep`` (every :class:`Broker`
    implements it), not a bare ``time.sleep``: ``IBBroker.sleep`` pumps
    ``ib_async``'s event loop so a multi-second wait doesn't also starve
    quote and order-status processing. A test that injects its own ``bucket``
    or ``retry`` controls their ``sleep_fn`` itself, unaffected by this.
    """

    def __init__(self, inner, *, rate: float = 10.0, burst: float | None = None,
                 max_retries: int = 5, base_delay: float = 0.5, max_delay: float = 20.0,
                 jitter: float = 0.5, bucket: TokenBucket | None = None,
                 retry: RetryPolicy | None = None):
        self._inner = inner
        sleep_fn = getattr(inner, "sleep", None) or time.sleep
        self._bucket = bucket if bucket is not None else TokenBucket(rate, burst, sleep_fn=sleep_fn)
        self._retry = retry if retry is not None else RetryPolicy(
            max_retries, base_delay, max_delay, jitter, sleep_fn=sleep_fn)

    def _gated(self, name, attr, args, kwargs):
        cost_fn = DATA_METHOD_COST.get(name)
        cost = cost_fn(args, kwargs) if cost_fn is not None else 1.0

        def call():
            self._bucket.acquire(cost, label=name)
            return attr(*args, **kwargs)
        return self._retry.call(call, label=name)

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in DATA_METHODS or not callable(attr):
            return attr

        def wrapped(*args, **kwargs):
            return self._gated(name, attr, args, kwargs)
        return wrapped


def build(inner, cfg) -> RequestGateway:
    """Build the gateway from :class:`spx_noon.config.Config`'s own tunables."""
    return RequestGateway(
        inner,
        rate=cfg.gateway_rate_per_s,
        burst=cfg.gateway_burst,
        max_retries=cfg.gateway_max_retries,
        base_delay=cfg.gateway_base_delay_s,
        max_delay=cfg.gateway_max_delay_s,
        jitter=cfg.gateway_jitter,
    )
