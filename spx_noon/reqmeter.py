"""Shared, broker-agnostic outbound-request counter.

``IBBroker`` and ``TastyBroker`` both count every call that reaches their
broker — quote subscribe/unsubscribe, contract/chain lookup, history, account
read, and order action — through one :class:`ReqMeter` each, summarised once a
minute. Only call counts, a per-second peak, and an open-subscription gauge
are kept, so the summary line carries no account id, no order ref, and no con
id. Counting is purely observational: :meth:`ReqMeter.count` never raises, so
it can never delay a call or alter what the broker does.
"""
from __future__ import annotations

import logging

log = logging.getLogger("spx_noon.reqmeter")

#: How often the request summary goes to the log, in seconds of broker time.
REQ_LOG_EVERY_S = 60.0


class ReqMeter:
    """Counts the calls a broker makes that are worth watching, by caller.

    ``req`` and ``cancel`` are the pair that churns — a subscribe and the
    unsubscribe that undoes it; every other counted call is ``other``, so one
    line shows the split. ``callers`` is every caller tag this broker counts,
    in the order the summary prints them, printed even when a tag's count is
    zero so a quiet stretch still shows the full shape of the line.
    """

    def __init__(self, started, callers=(), every_s: float = REQ_LOG_EVERY_S):
        self.started = started
        self.callers = tuple(callers)
        self.every_s = float(every_s)
        self.req: dict[str, int] = {}
        self.cancel: dict[str, int] = {}
        self.other: dict[str, int] = {}
        self._sec_bucket = None
        self._sec_count = 0
        self._peak_per_sec = 0
        self._subs = 0
        self._peak_subs = 0

    def _book(self, kind: str) -> dict:
        return {"req": self.req, "cancel": self.cancel, "other": self.other}[kind]

    def count(self, kind: str, caller: str, n: int = 1, *, now=None) -> None:
        book = self._book(kind)
        n = int(n)
        book[caller] = book.get(caller, 0) + n
        if now is None:
            return
        bucket = int(now.timestamp())
        if bucket != self._sec_bucket:
            self._sec_bucket = bucket
            self._sec_count = 0
        self._sec_count += n
        if self._sec_count > self._peak_per_sec:
            self._peak_per_sec = self._sec_count

    def note_subs(self, n: int) -> None:
        """Record the open option-subscription count right now."""
        self._subs = max(0, int(n))
        if self._subs > self._peak_subs:
            self._peak_subs = self._subs

    def due(self, now) -> bool:
        return (now - self.started).total_seconds() >= self.every_s

    def summary(self, now) -> str:
        minutes = max((now - self.started).total_seconds(), 0.0) / 60.0
        reqs, cancels = sum(self.req.values()), sum(self.cancel.values())
        others = sum(self.other.values())
        total = reqs + cancels + others

        def rate(total: int) -> float:
            return total / minutes if minutes > 0 else 0.0

        split = []
        for caller in self.callers:
            shown = " ".join(
                f"{label}={self._book(kind).get(caller, 0)}"
                for kind, label in (("req", "req"), ("cancel", "cancel"), ("other", "calls"))
                if self._book(kind).get(caller, 0)
            )
            split.append(f"{caller} {shown or '0'}")
        return (
            f"requests over {minutes:.1f} min: total {total} ({rate(total):.1f}/min) "
            f"req {reqs} ({rate(reqs):.1f}/min) cancel {cancels} ({rate(cancels):.1f}/min) "
            f"other {others} ({rate(others):.1f}/min); "
            f"peak/s {self._peak_per_sec}; option subs now={self._subs} peak={self._peak_subs}; "
            + ", ".join(split)
        )

    def flush(self, now, logger=log) -> str:
        """Log the window and start a new one. The subscription gauge carries over."""
        line = self.summary(now)
        logger.info("%s", line)
        self.started = now
        self.req.clear()
        self.cancel.clear()
        self.other.clear()
        self._sec_bucket = None
        self._sec_count = 0
        self._peak_per_sec = 0
        self._peak_subs = self._subs
        return line
