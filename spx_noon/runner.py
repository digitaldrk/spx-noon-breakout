"""One noon session.

Waits for the 12:00–1:00 PM ET closes, takes the first qualifying bar, and
sends at most one spread. The signal is the first window close beyond PDH/PDL.
A day whose 10:15–11:00 closes already broke PDH/PDL is skipped. The long leg
is the 80 delta, and the exit is three clocks: +8 SPX points, else flat two
hours after the entry bar, and a 3:50 PM ET hard flat for a spread neither of
those managed to sell.

Paper on a Mac goes to TWS 7497, and IBKR live — config ``mode`` ``live`` with
a non-``D`` account — goes to TWS 7496 or IB Gateway 4001 and keeps its own
book and position file. Tastytrade live previews, then approves its own ticket.
Nothing waits on a human.
"""
from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .calendar import trading_day_status
from .config import (
    SafetyError,
    load_config,
    log_order,
    redact_account,
    startup_banner,
)
from .logbook import Outputs
from .notify import Notifier
from .pricing import HARD_FLAT, floor_tick, hard_flat_deadline, time_exit_deadline, trade_pnl
from . import resume
from .strategy import (
    build_order_plan,
    close_time,
    decision_closes,
    lookup_quote,
    morning_break,
    pdh_pdl,
    point_exit_reached,
    qualifies,
    session_bars,
    bar_closing_at,
    EXIT_POINTS,
    WINDOW_CLOSES,
)
from .pricing import spread_prices

ET = ZoneInfo("America/New_York")
log = logging.getLogger("spx_noon.runner")


@dataclass
class _State:
    working: dict | None = None
    position: dict | None = None
    consumed: set = field(default_factory=set)
    seq: int = 1
    done_for_day: bool = False
    halt: bool = False


def _setup_logging(cfg) -> None:
    cfg.ensure_dirs()
    path = cfg.state_dir / f"bot_{datetime.now(ET):%Y-%m-%d}.log"
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.FileHandler(path), logging.StreamHandler()],
        )
    # ib_async logs the whole order, account included, at INFO. Redact before it can.
    if cfg.broker == "ibkr":
        redact_account(cfg.broker_account)


def _resolve_account(cfg, broker) -> str:
    accounts = [str(item) for item in (broker.managed_accounts() or [])]
    if cfg.broker == "tasty":
        return _tasty_account(cfg.broker_account, accounts)
    if cfg.broker == "ibkr":
        from .ib import check_accounts
        return check_accounts(cfg, accounts)
    if cfg.broker_account:
        return cfg.broker_account
    if not accounts:
        raise SafetyError("broker reported no account")
    return str(accounts[0])


def _tasty_account(want: str, accounts: list[str]) -> str:
    if not accounts:
        raise SafetyError("tastytrade reported no account")
    want = str(want or "").strip()
    if not want:
        if len(accounts) == 1:
            return accounts[0]
        raise SafetyError("tastytrade returned more than one account; "
                          "set broker_account to the one to use")
    exact = [acct for acct in accounts if acct == want]
    if len(exact) == 1:
        return exact[0]
    suffix = [acct for acct in accounts if acct.endswith(want)]
    if len(suffix) == 1:
        return suffix[0]
    raise SafetyError(f"account {want} does not match exactly one tastytrade account")


def _verify_ibkr(cfg, broker) -> str:
    """Check the accounts TWS reports, then announce the banner. Runs before the
    calendar check so a day that will not trade still shows what is armed."""
    from .ib import check_accounts
    account = check_accounts(cfg, broker.managed_accounts())
    redact_account(account)  # a blank paper account is only known once TWS answers
    banner = startup_banner(cfg, account)
    log.info("%s", banner)
    print(banner, flush=True)
    return account


def _connect(cfg, broker) -> None:
    attempts = 1 if cfg.broker == "sim" else max(1, int(cfg.connect_retries))
    last = None
    for n in range(attempts):
        try:
            broker.connect()
            return
        except SafetyError:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            log.warning("connect failed (%s/%s): %s", n + 1, attempts, exc)
            if n + 1 < attempts:
                broker.sleep(30)
    raise SafetyError(f"could not connect: {last}")


def _filled(state: dict | None) -> bool:
    return bool(state and state.get("status") == "Filled" and float(state.get("filled") or 0) >= 1
                and float(state.get("avg_price") or 0) > 0)


def _safe_state(broker, order_id):
    if order_id is None:
        return None
    try:
        return broker.order_state(order_id)
    except Exception:  # noqa: BLE001
        return None


def _next_decision(close_at: datetime, grace: timedelta) -> datetime:
    current = close_at.timetz().replace(tzinfo=None)
    for stamp in WINDOW_CLOSES:
        if stamp > current:
            return datetime.combine(close_at.date(), stamp, close_at.tzinfo)
    return close_at + grace


def _subscribe(cfg, broker, spot: float, expiry: str) -> bool:
    """Ask for the band; return whether the broker is still paced-filling it.

    ``True`` means ``ensure_options`` has not yet asked about or requested
    every line the band wants, so ``broker.option_quotes()`` right after this
    call is not the full picture a decision needs — see issue #57.
    """
    strikes = broker.chain_strikes(expiry) or []
    band = [strike for strike in strikes if abs(float(strike) - spot) <= cfg.chain_band_pts]
    band = sorted(band, key=lambda strike: abs(float(strike) - spot))[: cfg.max_option_lines]
    if band:
        broker.ensure_options(expiry, band)
    return broker.quotes_pending()


def _prices_for(quotes, pos) -> dict | None:
    long_q = lookup_quote(quotes, pos["long_strike"], pos["right"])
    short_q = lookup_quote(quotes, pos["short_strike"], pos["right"])
    if long_q is None or short_q is None:
        return None
    return spread_prices(long_q, short_q)


QUOTE_MAX_AGE_S = 30.0


def _quote_stale(quote, now: datetime, max_age: float = QUOTE_MAX_AGE_S) -> bool:
    ts = getattr(quote, "time", None)
    if ts is None:
        return False
    return (now - ts).total_seconds() > max_age


def _plan_quotes_stale(quotes, plan, now: datetime) -> bool:
    needed = (
        (plan.long_strike, plan.right),
        (plan.short_strike, plan.right),
        (plan.atm, "C"),
        (plan.atm, "P"),
    )
    for strike, right in needed:
        quote = lookup_quote(quotes, strike, right)
        if quote is not None and _quote_stale(quote, now):
            return True
    return False


def _still_in_grace(close_at: datetime, now: datetime, grace: timedelta) -> bool:
    return now < close_at + grace - timedelta(seconds=1)


def _await_terminal(broker, order_id, seconds: float):
    """Poll until the order is filled or done, or the wait runs out."""
    status = _safe_state(broker, order_id)
    if seconds <= 0 or status is None or status.get("done") or _filled(status):
        return status
    deadline = broker.now() + timedelta(seconds=seconds)
    while status and not status.get("done") and not _filled(status) and broker.now() < deadline:
        broker.sleep(1)
        status = _safe_state(broker, order_id)
    return status


def _pos_expiry(pos: dict) -> str:
    entry = pos.get("entry_close")
    if isinstance(entry, datetime):
        return entry.strftime("%Y%m%d")
    return str(pos.get("date") or "").replace("-", "")


def _leg_keys(pos: dict) -> list[tuple[float, str]]:
    """The spread's two lines, as the broker keys them: ``(strike, right)``."""
    right = str(pos.get("right") or "")
    return [(float(pos["long_strike"]), right), (float(pos["short_strike"]), right)]


def _pin_spread(broker, expiry: str, pos: dict) -> None:
    """Pin the legs of the open spread, or of the working entry, for this expiry."""
    pin = getattr(broker, "pin_options", None)
    if not callable(pin):
        return
    try:
        pin(expiry, _leg_keys(pos))
    except Exception as exc:  # noqa: BLE001
        log.warning("could not pin the spread's legs: %s", exc)


def _clear_pins(broker) -> None:
    """Nothing is held any more: the spread is flat and no entry is working."""
    pin = getattr(broker, "pin_options", None)
    if not callable(pin):
        return
    try:
        pin("", None)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not clear the option pins: %s", exc)


def _ensure_position_quotes(cfg, broker, pos: dict) -> None:
    """Keep the open spread's two lines subscribed. One call, and it never shrinks.

    The legs are pinned first, so ``ensure_options`` holds them whatever the spot
    does and whatever band a decision-window call asks for. The band itself is
    ``_subscribe``'s job, on the decision path only: refreshing it here is what
    cancelled and re-requested the whole book every five seconds.
    """
    expiry = _pos_expiry(pos)
    if not expiry:
        return
    try:
        _pin_spread(broker, expiry, pos)
        broker.ensure_options(expiry, [strike for strike, _right in _leg_keys(pos)])
    except Exception as exc:  # noqa: BLE001
        log.warning("could not subscribe the open spread: %s", exc)


def _ticket_text(plan, account: str = "", *, broker: str = "") -> str:
    if broker == "tasty":
        tail = "No stop. Tastytrade live auto-approves this ticket. The price cap is the mid limit."
    else:
        tail = "No stop."
    flat = f"{time_exit_deadline(plan.entry_close):%H:%M}"
    lines = [
        f"{plan.direction} debit vertical  1 spread",
        f"SPX {plan.spot:.2f}   PDH {plan.pdh:.2f}   PDL {plan.pdl:.2f}",
        f"expected move {plan.em:.2f}   width {plan.width}",
        f"long {plan.long_strike:.0f}{plan.right} Δ {plan.long_delta:.3f}",
        f"short {plan.short_strike:.0f}{plan.right} Δ {plan.short_delta if plan.short_delta is not None else float('nan'):.3f}",
        f"mid {plan.mid:.2f}   natural {plan.natural:.2f}   slippage {plan.slippage_per_side:.3f}/side",
        f"limit {plan.limit:.2f}   exit +{EXIT_POINTS:.0f} SPX points, flat at {flat} ET, "
        f"or hard flat at {HARD_FLAT:%H:%M} ET",
        tail,
    ]
    if account:
        lines.append(f"account ending {str(account)[-3:]}")
    return "\n".join(lines)


def _base_row(pos, mode: str) -> dict:
    return {
        "date": pos["entry_close"].date(),
        "timestamp": pos["entry_close"],
        "direction": pos["direction"],
        "spx": pos["spx"],
        "pdh": pos["pdh"],
        "pdl": pos["pdl"],
        "expected_move": pos["em"],
        "width": pos["width"],
        "long_strike": pos["long_strike"],
        "short_strike": pos["short_strike"],
        "long_delta": pos["long_delta"],
        "short_delta": pos["short_delta"],
        "spread_mid": pos["mid"],
        "mode": mode,
        "note": pos.get("note", ""),
    }


def _persist(cfg, pos) -> None:
    payload = dict(pos)
    for key in ("entry_close", "deadline", "cancel_after"):
        if isinstance(payload.get(key), datetime):
            payload[key] = payload[key].isoformat()
    resume.save(cfg.state_dir, payload, live=cfg.ibkr_live)


def _restore_dt(value):
    if isinstance(value, datetime) or value in (None, ""):
        return value
    return datetime.fromisoformat(str(value))


def _row_from_plan(order_plan, mode: str, reason: str, **extra) -> dict:
    """A trade-log row for a candidate that never became a position."""
    pos = _pos_from_plan(order_plan, fill=None)
    row = _base_row(pos, mode)
    row["fill_price"] = extra.get("fill_price", "")
    row["slippage_vs_mid"] = extra.get("slippage_vs_mid", order_plan.natural - order_plan.mid)
    row["slippage_per_side"] = extra.get("slippage_per_side", order_plan.slippage_per_side)
    row["exit_reason"] = reason
    row["exit_time"] = extra.get("exit_time", "")
    row["exit_fill"] = extra.get("exit_fill", "")
    row["pnl"] = extra.get("pnl", "")
    row["fees"] = extra.get("fees", "")
    return row


def _live_print(broker):
    """The live SPX print, or None. A broker that cannot answer is not a hit."""
    try:
        px = broker.spx_px()
    except Exception:  # noqa: BLE001
        log.warning("SPX print unavailable", exc_info=True)
        return None
    return getattr(px, "value", None)


def _skip_row(cfg, when: datetime, pdh: float, pdl: float, reason: str, note: str) -> dict:
    """A trade-log row for a day that was never a candidate: no strikes, no fill."""
    return {
        "date": when.date(),
        "timestamp": when,
        "pdh": pdh,
        "pdl": pdl,
        "exit_reason": reason,
        "mode": cfg.mode,
        "note": note,
    }


def _pos_from_plan(order_plan, fill, **extra) -> dict:
    """The saved position dict. ``order_plan`` is today's :class:`OrderPlan`."""
    plan = order_plan
    entry_close = plan.entry_close
    pos = {
        "date": entry_close.date().isoformat(),
        "status": "working",
        "direction": plan.direction,
        "right": plan.right,
        "spx": plan.spot,
        "pdh": plan.pdh,
        "pdl": plan.pdl,
        "em": plan.em,
        "width": plan.width,
        "long_strike": plan.long_strike,
        "short_strike": plan.short_strike,
        "long_delta": plan.long_delta,
        "short_delta": plan.short_delta,
        "mid": plan.mid,
        "limit": plan.limit,
        "entry_close": entry_close,
        "deadline": time_exit_deadline(entry_close),
        "legs": plan.legs(),
        "note": (
            f"break {plan.trigger_close.isoformat(timespec='minutes')} "
            f"low {plan.trigger_low:.2f} high {plan.trigger_high:.2f}"
        ),
        "tp_order_id": None,
        "entry_order_id": None,
        "fill_price": fill,
    }
    pos.update(extra)
    return pos


def _open_position(cfg, broker, notifier, state: _State, working: dict, fill: float) -> None:
    plan = working["order_plan"]
    pos = _pos_from_plan(
        plan, fill,
        status="open",
        fill_price=fill,
        account=working["account"],
        ref=working["ref"],
        ticket=working.get("ticket"),
        entry_order_id=working["id"],
        mode=cfg.mode,
        had_fill=True,
    )
    state.working = None
    state.done_for_day = True
    state.position = pos
    _persist(cfg, pos)
    _ensure_position_quotes(cfg, broker, pos)
    notifier.alert(
        "Noon filled",
        f"{pos['direction']} filled {fill:.2f} (mid was {plan.mid:.2f}). "
        f"selling at +{EXIT_POINTS:.0f} SPX points. "
        f"Flat at {pos['deadline']:%H:%M} ET, hard flat at {HARD_FLAT:%H:%M} ET. No stop.",
    )


def _hard_flat_at(pos: dict) -> datetime | None:
    """3:50 PM ET on this position's own day, or None when the file has no day."""
    entry = pos.get("entry_close")
    if isinstance(entry, datetime):
        return hard_flat_deadline(entry)
    try:
        return hard_flat_deadline(date.fromisoformat(str(pos.get("date") or "")))
    except ValueError:
        return None


def _flat_reason_at(pos: dict, now: datetime, reason: str) -> str:
    """The reason to write: the clock when the fill is recorded decides.

    A +8 or two-hour sell can go out at 3:49 and fill during the wait, on the
    far side of 3:50. That fill is the hard flat, and there is no second reason
    field. Anything before 3:50 keeps today's reason.
    """
    if reason not in ("points", "time"):
        return reason
    hard_flat_at = _hard_flat_at(pos)
    if hard_flat_at is not None and now >= hard_flat_at:
        return "hard_flat"
    return reason


def _record_exit(cfg, broker, notifier, out: Outputs, state: _State, exit_fill: float,
                 reason: str, prices: dict | None) -> None:
    pos = state.position
    now = broker.now()
    reason = _flat_reason_at(pos, now, reason)
    pnl, fees = trade_pnl(pos["fill_price"], exit_fill)
    entry_slip = pos["fill_price"] - pos["mid"]
    exit_mid = None if prices is None else prices.get("mid")
    exit_slip = None if exit_mid is None else exit_mid - exit_fill
    row = _base_row(pos, cfg.mode)
    row.update({
        "fill_price": pos["fill_price"],
        "slippage_vs_mid": entry_slip,
        "slippage_per_side": entry_slip / 2.0,
        "exit_time": now,
        "exit_reason": reason,
        "exit_fill": exit_fill,
        "exit_slippage_vs_mid": exit_slip if exit_slip is not None else "",
        "exit_slippage_per_side": (exit_slip / 2.0) if exit_slip is not None else "",
        "pnl": pnl,
        "fees": fees,
    })
    out.append_trade(row)
    resume.mark_closed(cfg.state_dir, live=cfg.ibkr_live)
    if cfg.live:
        try:
            broker.finish_ticket()
        except Exception:  # noqa: BLE001
            log.warning("finish_ticket failed", exc_info=True)
    notifier.alert(
        f"Noon exit {reason}",
        f"exit {exit_fill:.2f}  pnl {pnl:.2f} after fees {fees:.2f}",
    )
    state.position = None
    # Flat, and nothing is working: the legs stop being held.
    if state.working is None:
        _clear_pins(broker)


def _flatten(cfg, broker, notifier, out, state, reason: str, prices: dict | None) -> bool:
    pos = state.position
    if int(pos.get("exit_attempts") or 0) >= 3:
        if not pos.get("flat_gave_up"):
            pos["flat_gave_up"] = True
            notifier.alert(
                "Noon flatten stuck",
                "three exit attempts failed; no further sells. Close the spread by hand.",
            )
            try:
                _persist(cfg, pos)
            except Exception:  # noqa: BLE001
                log.exception("could not save the flatten stop")
        return False
    existing = pos.get("exit_order_id")
    if existing:
        status = _await_terminal(broker, existing, 0)
        if _filled(status):
            _record_exit(cfg, broker, notifier, out, state, status["avg_price"], reason, prices)
            return True
        if status and not status.get("done"):
            log_order(cfg, logging.INFO,
                      "flatten %s is still working; not sending another sell", existing)
            return False
    bid = None if prices is None else prices.get("close_bid")
    if bid is None or bid <= 0:
        if broker.now() < pos["deadline"] + timedelta(seconds=cfg.exit_wait_s):
            log.info("waiting for a positive spread bid to flatten")
            return False
        if not pos.get("flat_alerted"):
            pos["flat_alerted"] = True
            notifier.alert("Noon flatten", "no positive bid at the deadline; one last 0.05 sell")
        limit = 0.05
    else:
        limit = max(0.05, floor_tick(bid))
    pos["exit_attempts"] = int(pos.get("exit_attempts") or 0) + 1
    try:
        order_id = broker.place_combo(
            pos["legs"], "SELL", 1, limit, pos["account"], pos["ref"] + "F", tif="DAY")
    except Exception:  # noqa: BLE001
        log_order(cfg, logging.ERROR, "flatten order was not accepted", exc_info=True)
        return False
    pos["exit_order_id"] = order_id
    log_order(cfg, logging.INFO, "flatten %s working at %.2f (%s)", order_id, limit, reason)
    try:
        _persist(cfg, pos)
    except Exception:  # noqa: BLE001
        log_order(cfg, logging.ERROR, "flatten %s is working but was not saved", order_id,
                  exc_info=True)
    status = _await_terminal(broker, order_id, cfg.exit_wait_s)
    if _filled(status):
        fresh = _prices_for(broker.option_quotes(), pos)
        _record_exit(cfg, broker, notifier, out, state, status["avg_price"], reason, fresh or prices)
        return True
    if not (status and status.get("done")):
        try:
            broker.cancel(order_id)
        except Exception:  # noqa: BLE001
            log_order(cfg, logging.WARNING, "cancel flatten failed", exc_info=True)
        status = _await_terminal(broker, order_id, cfg.exit_wait_s)
        if _filled(status):
            _record_exit(cfg, broker, notifier, out, state, status["avg_price"], reason, prices)
            return True
        if status and not status.get("done"):
            return False
    log_order(cfg, logging.WARNING, "flatten order %s did not fill at %.2f", order_id, limit)
    pos["exit_order_id"] = None
    return False


def _clear_leftover_close(cfg, broker, notifier, out, state: _State, prices) -> bool:
    """A position file from an older build may still name a resting close.

    If that order already filled, the spread is flat and this records it.
    Otherwise it is cancelled, and the session manages the point exit itself.
    """
    pos = state.position
    order_id = pos.get("tp_order_id")
    if not order_id:
        return False
    status = _safe_state(broker, order_id)
    if _filled(status):
        _record_exit(cfg, broker, notifier, out, state, status["avg_price"], "exit", prices)
        return True
    try:
        broker.cancel(order_id)
    except Exception:  # noqa: BLE001
        log_order(cfg, logging.WARNING, "cancel leftover close failed", exc_info=True)
    status = _await_terminal(broker, order_id, cfg.exit_wait_s)
    if _filled(status):
        _record_exit(cfg, broker, notifier, out, state, status["avg_price"], "exit", prices)
        return True
    if status and not status.get("done"):
        log_order(cfg, logging.WARNING, "leftover close %s still working", order_id)
        return False
    pos["tp_order_id"] = None
    return False


def _hard_flat_reset(cfg, pos: dict) -> None:
    """Give the 3:50 backstop its own three sells, once per position.

    The two-hour sells may already have run the counter out and given up. The
    latch is saved before any new sell goes out, so a later loop — and a
    restart that reloads this file — does not clear the counter a second time.
    An exit order that is still working is left alone: ``_flatten`` refuses a
    second sell while it is open.
    """
    pos["hard_flat_reset"] = True
    pos["exit_attempts"] = 0
    pos["flat_gave_up"] = False
    pos["flat_alerted"] = False
    log_order(cfg, logging.INFO, "%s ET hard flat: three more sells on the open spread",
              f"{HARD_FLAT:%H:%M}")
    try:
        _persist(cfg, pos)
    except Exception:  # noqa: BLE001
        log_order(cfg, logging.ERROR,
                  "the hard-flat reset was not saved; selling anyway", exc_info=True)


def _manage_position(cfg, broker, notifier, out, state: _State) -> bool:
    """Return True when the spread is flat.

    +8 points from the entry print, else the two-hour deadline, else the
    3:50 PM ET hard flat. The hit latches. A sell that was rejected, had no
    bid, or is still working keeps being worked even if the print comes back
    under +8, including across a restart. There is no premium target and no
    stop.

    At 3:50 a spread is still open that the first two clocks did not sell. The
    counter is cleared once there, the reason becomes ``hard_flat`` — including
    for a sell that went out before 3:50 and fills after it, which
    :func:`_flat_reason_at` settles at record time — and after those three
    sells the existing give-up alert is the end of it.
    """
    pos = state.position
    now = broker.now()
    _ensure_position_quotes(cfg, broker, pos)
    prices = _prices_for(broker.option_quotes(), pos)
    if _clear_leftover_close(cfg, broker, notifier, out, state, prices):
        return True
    if state.position is None:
        return True
    pos = state.position
    if not pos.get("points_hit") and point_exit_reached(
            pos["right"], pos.get("spx"), _live_print(broker)):
        pos["points_hit"] = True
        log_order(cfg, logging.INFO, "point exit: SPX is %.1f points through %.2f",
                  EXIT_POINTS, float(pos.get("spx") or 0.0))
        try:
            _persist(cfg, pos)
        except Exception:  # noqa: BLE001
            log_order(cfg, logging.ERROR,
                      "the point exit was not saved; selling anyway", exc_info=True)
    hard_flat_at = _hard_flat_at(pos)
    hard = hard_flat_at is not None and now >= hard_flat_at
    if hard and not pos.get("hard_flat_reset"):
        _hard_flat_reset(cfg, pos)
    hit = bool(pos.get("points_hit"))
    if not hard and not hit and now < pos["deadline"]:
        return False
    reason = "hard_flat" if hard else ("points" if hit else "time")
    return _flatten(cfg, broker, notifier, out, state, reason, prices)


def _poll_working(cfg, broker, notifier, out, state: _State) -> None:
    working = state.working
    status = _safe_state(broker, working["id"])
    if _filled(status):
        _open_position(cfg, broker, notifier, state, working, status["avg_price"])
        return
    if broker.now() < working["cancel_after"]:
        return
    try:
        broker.cancel(working["id"])
    except Exception:  # noqa: BLE001
        log_order(cfg, logging.WARNING, "cancel entry failed", exc_info=True)
    status = _await_terminal(broker, working["id"], cfg.exit_wait_s)
    if _filled(status):
        _open_position(cfg, broker, notifier, state, working, status["avg_price"])
        return
    if status is None or not status.get("done"):
        working["cancel_after"] = broker.now() + timedelta(seconds=max(cfg.exit_wait_s, 5))
        log_order(cfg, logging.WARNING,
                  "entry %s still working after cancel; keeping it", working["id"])
        return
    out.append_trade(_row_from_plan(working["order_plan"], cfg.mode, "skip_no_fill"))
    notifier.alert("Noon no fill", f"entry {working['ref']} cancelled unfilled. Not chasing.")
    state.working = None
    _clear_pins(broker)
    resume.mark_closed(cfg.state_dir, live=cfg.ibkr_live)


def _revalidate(cfg, broker, breakout, spot: float, expiry: str):
    """Rebuild the plan from fresh quotes after the preview comes back clean."""
    try:
        _subscribe(cfg, broker, spot, expiry)
        quotes = broker.option_quotes()
    except Exception as exc:  # noqa: BLE001
        log.warning("revalidate quotes failed: %s", exc)
        return None
    fresh_spot = broker.spx_px().value or spot
    plan, _reason = build_order_plan(breakout, quotes, float(fresh_spot))
    if plan is None or _plan_quotes_stale(quotes, plan, broker.now()):
        return None
    return plan


def _maybe_enter(cfg, broker, notifier, out, state: _State, account: str, closes) -> None:
    if state.done_for_day or state.halt or state.working or state.position:
        return
    now = broker.now()
    grace = timedelta(seconds=cfg.decision_grace_s)
    for close_at in closes:
        if close_at in state.consumed:
            continue
        if now < close_at:
            return
        if now > close_at + grace:
            state.consumed.add(close_at)
            log.info("missed the %s close", close_at.strftime("%H:%M"))
            continue
        bars = broker.spx_bars_15m()
        bar = bar_closing_at(bars, close_at)
        if bar is None:
            log.info("15m bar closing %s is not in history yet", close_at.strftime("%H:%M"))
            return
        levels = pdh_pdl(bars, close_at.date())
        if levels is None:
            state.consumed.add(close_at)
            log.info("no prior session for %s", close_at.date())
            continue
        pdh, pdl, _session = levels
        today = session_bars(bars, close_at.date(), now)
        broke = morning_break(today, pdh, pdl)
        if broke is not None:
            state.done_for_day = True
            note = (f"morning break {close_time(broke):%H:%M} close {broke.c:.2f} "
                    f"PDH {pdh:.2f} PDL {pdl:.2f}")
            out.append_trade(_skip_row(cfg, close_at, pdh, pdl, "skip_morning", note))
            log.info("%s; no trade today", note)
            notifier.alert(
                "Noon skip",
                f"the 10:15–11:00 window already broke "
                f"({close_time(broke):%H:%M} close {broke.c:.2f}). No trade today.",
            )
            return
        breakout = qualifies(bar, today, pdh, pdl)
        if breakout is None:
            state.consumed.add(close_at)
            log.info("no breakout on the %s close", close_at.strftime("%H:%M"))
            continue
        spot = broker.spx_px().value
        if spot is None:
            log.info("SPX quote missing; will retry the %s close", close_at.strftime("%H:%M"))
            return
        expiry = close_at.strftime("%Y%m%d")
        try:
            pending = _subscribe(cfg, broker, float(spot), expiry)
            quotes = broker.option_quotes()
        except Exception as exc:  # noqa: BLE001
            log.warning("chain unavailable: %s", exc)
            return
        plan, reason = build_order_plan(breakout, quotes, float(spot))
        stale = plan is not None and _plan_quotes_stale(quotes, plan, broker.now())
        if plan is None or stale or pending:
            # ``pending``: the band is still paced-filling, so ``quotes`` is not
            # the full picture yet — a plan found from it may not be the plan
            # the full band would pick. Wait for it like any other missing
            # quote, not commit to it (#57, Acceptance Criterion 1).
            if _still_in_grace(close_at, broker.now(), grace):
                why = reason or ("stale" if stale else "filling the quote band")
                log.info("waiting on quotes for %s (%s)", close_at.strftime("%H:%M"), why)
                return
            state.consumed.add(close_at)
            log.info("giving up on %s: %s", close_at.strftime("%H:%M"), reason or "stale")
            continue
        state.consumed.add(close_at)
        if plan.skip:
            out.append_trade(_row_from_plan(plan, cfg.mode, "skip_slippage"))
            notifier.alert(
                "Noon skip",
                f"slippage {plan.slippage_per_side:.3f}/side is over 0.20. Not chasing.",
            )
            continue
        if not cfg.sends_orders():
            out.append_trade(_row_from_plan(plan, cfg.mode, "dry_signal",
                                            slippage_vs_mid="", slippage_per_side=""))
            notifier.alert(
                "Noon signal (not sent)",
                _ticket_text(plan, broker=cfg.broker),
            )
            state.done_for_day = True
            return
        ticket = None
        if cfg.live:
            ticket = f"N{now:%H%M%S}"
            try:
                preview = broker.preview_combo(plan.legs(), "BUY", 1, plan.limit, tif="DAY",
                                               account=account)
            except Exception as exc:  # noqa: BLE001
                log.warning("preview failed: %s", exc)
                preview = {"ok": False, "rejects": [str(exc)]}
            notifier.alert("Noon ticket " + ticket,
                           _ticket_text(plan, account, broker=cfg.broker))
            if not preview.get("ok", False):
                out.append_trade(_row_from_plan(plan, cfg.mode, "skip_preview"))
                continue
            if broker.now() > close_at + grace:
                out.append_trade(_row_from_plan(plan, cfg.mode, "skip_stale"))
                notifier.alert("Noon skipped", f"{ticket} decision window closed")
                continue
            fresh = _revalidate(cfg, broker, breakout, float(spot), expiry)
            if fresh is None or fresh.skip:
                out.append_trade(_row_from_plan(plan, cfg.mode, "skip_stale"))
                notifier.alert("Noon skipped", f"{ticket} quotes moved or went stale")
                continue
            plan = fresh
            broker.approve_ticket(ticket, plan.limit)
        ref = f"SPXNOON-{close_at:%Y%m%d}-{state.seq}"
        state.seq += 1
        try:
            order_id = broker.place_combo(plan.legs(), "BUY", 1, plan.limit, account, ref, tif="DAY")
        except Exception as exc:  # noqa: BLE001
            log_order(cfg, logging.ERROR, "entry order failed", exc_info=True)
            notifier.alert("Entry failed", str(exc))
            if cfg.live:
                try:
                    broker.finish_ticket()
                except Exception:  # noqa: BLE001
                    pass
            state.halt = True
            return
        working = _pos_from_plan(plan, None, status="working", account=account,
                                 ref=ref, ticket=ticket, entry_order_id=order_id, mode=cfg.mode)
        working["id"] = order_id
        working["order_plan"] = plan
        working["cancel_after"] = _next_decision(close_at, grace)
        state.working = working
        # The entry is working, so its legs are held from here until the spread is
        # flat and nothing is working again.
        _pin_spread(broker, expiry, working)
        # ``order_plan`` is the OrderPlan object and is not written to disk.
        _persist(cfg, {k: v for k, v in working.items() if k != "order_plan"})
        log_order(cfg, logging.INFO, "working entry %s limit %.2f", ref, plan.limit)
        return


def _sleep_for(cfg, broker, state: _State, closes) -> None:
    now = broker.now()
    step = timedelta(seconds=cfg.loop_interval_s)
    if state.position is not None:
        wake = min(state.position["deadline"], now + step)
    elif state.working is not None:
        wake = min(state.working["cancel_after"], now + step)
    else:
        pending = [c for c in closes if c not in state.consumed and c <= now]
        upcoming = [c for c in closes if c not in state.consumed and c > now]
        if pending:
            wake = now + timedelta(seconds=min(cfg.loop_interval_s, 5))
        elif upcoming:
            wake = upcoming[0]
        else:
            wake = now + step
    delay = (wake - now).total_seconds()
    broker.sleep(cfg.loop_interval_s if delay <= 0 else delay)


def _window_finished(broker, state: _State, closes, grace: timedelta) -> bool:
    now = broker.now()
    for close_at in closes:
        if close_at not in state.consumed and now <= close_at + grace:
            return False
    return state.working is None and state.position is None


def _load_saved(cfg, broker, state: _State, saved: dict) -> None:
    pos = dict(saved)
    pos["entry_close"] = _restore_dt(pos.get("entry_close"))
    pos["deadline"] = _restore_dt(pos.get("deadline"))
    if pos.get("cancel_after"):
        pos["cancel_after"] = _restore_dt(pos["cancel_after"])
    pos["legs"] = [tuple(leg) for leg in pos.get("legs") or []]
    pos["fill_price"] = pos.get("fill_price")
    if pos.get("status") == "working":
        order_id = pos.get("entry_order_id")
        status = _safe_state(broker, order_id)
        if _filled(status):
            dummy = {
                "order_plan": _plan_shim(pos),
                "account": pos.get("account"),
                "ref": pos.get("ref"),
                "ticket": pos.get("ticket"),
                "id": order_id,
            }
            _open_position(cfg, broker, Notifier(cfg.home / "logs"), state, dummy, status["avg_price"])
            return
        if status and not status.get("done"):
            pos["id"] = order_id
            pos["order_plan"] = _plan_shim(pos)
            state.working = pos
            # The restored entry is still working, so its legs are held again.
            _pin_spread(broker, _pos_expiry(pos), pos)
            return
        resume.mark_closed(cfg.state_dir, live=cfg.ibkr_live)
        return
    if pos.get("fill_price"):
        pos["had_fill"] = True
    state.done_for_day = True
    state.position = pos
    _ensure_position_quotes(cfg, broker, pos)


class _PlanShim:
    """Just enough of OrderPlan for a restart that already has a fill."""

    def __init__(self, pos):
        self.direction = pos["direction"]
        self.right = pos["right"]
        self.spot = pos["spx"]
        self.pdh = pos["pdh"]
        self.pdl = pos["pdl"]
        self.em = pos["em"]
        self.width = pos["width"]
        self.long_strike = pos["long_strike"]
        self.short_strike = pos["short_strike"]
        self.long_delta = pos["long_delta"]
        self.short_delta = pos.get("short_delta")
        self.mid = pos["mid"]
        self.limit = pos.get("limit") or pos["mid"]
        self.entry_close = pos["entry_close"]
        self.natural = pos["mid"]
        self.slippage_per_side = 0.0
        self.trigger_close = pos["entry_close"]
        self.trigger_low = 0.0
        self.trigger_high = 0.0
        self._legs = pos["legs"]

    def legs(self):
        return self._legs


def _plan_shim(pos):
    return _PlanShim(pos)


def _write_report(cfg, out: Outputs, day, calendar_status) -> None:
    rows = out.read_trades(day)
    lines = [
        f"# Noon breakout {day.isoformat()}",
        "",
        f"Mode `{cfg.mode}`. Session {calendar_status['status']}.",
        "",
    ]
    if not rows:
        lines.append("No signal and no fill.")
    for row in rows:
        lines.append(
            f"- {row.get('timestamp') or ''} {row.get('direction') or ''} "
            f"{row.get('exit_reason') or ''} pnl {row.get('pnl') or 'n/a'}"
        )
    lines.append("")
    lines.append(
        f"80-delta debit, limit at mid, no premium target, skip the day on a "
        f"10:15–11:00 break of PDH/PDL, exit +{EXIT_POINTS:.0f} SPX points, flat "
        f"two hours after the entry bar, hard flat at {HARD_FLAT:%H:%M} ET."
    )
    out.write_report(day, "\n".join(lines) + "\n")


def run_session(cfg, broker, notifier=None) -> int:
    cfg.validate()
    cfg.ensure_dirs()
    notifier = notifier or Notifier(cfg.home / "logs")
    out = Outputs(cfg.state_dir, book="live" if cfg.ibkr_live else "paper")
    _connect(cfg, broker)
    try:
        verified = _verify_ibkr(cfg, broker) if cfg.broker == "ibkr" else None
        now = broker.now()
        day = now.date()
        try:
            hours, tz = broker.spx_hours()
        except Exception as exc:  # noqa: BLE001
            log.warning("market hours unavailable: %s", exc)
            hours, tz = None, None
        calendar_status = trading_day_status(day, hours, tz)
        out.write_status(day, {"calendar": calendar_status, "mode": cfg.mode, "broker": cfg.broker})
        if not calendar_status["trade_allowed"]:
            notifier.alert("Noon flat", f"{day} is {calendar_status['status']}. No trade.")
            _write_report(cfg, out, day, calendar_status)
            return 0
        starter = getattr(broker, "start_streams", None)
        if callable(starter):
            try:
                starter()
            except Exception:  # noqa: BLE001
                log.exception("quote stream did not start")
                return 1
        account = verified if verified is not None else _resolve_account(cfg, broker)
        state = _State()
        if resume.already_filled(cfg.state_dir, day, live=cfg.ibkr_live):
            log.info("already filled today; no second entry")
            state.done_for_day = True
        saved = resume.load_open(cfg.state_dir, day, live=cfg.ibkr_live)
        if saved:
            _load_saved(cfg, broker, state, saved)
        start = datetime.combine(day, cfg.t("start_not_before"), ET)
        if broker.now() < start:
            broker.sleep((start - broker.now()).total_seconds())
        closes = decision_closes(day, ET)
        grace = timedelta(seconds=cfg.decision_grace_s)
        while True:
            if state.position is not None:
                if _manage_position(cfg, broker, notifier, out, state):
                    break
                _sleep_for(cfg, broker, state, closes)
                continue
            if state.working is not None:
                _poll_working(cfg, broker, notifier, out, state)
                if state.position is not None or state.working is not None:
                    if state.position is None:
                        _sleep_for(cfg, broker, state, closes)
                    continue
            if state.halt or state.done_for_day:
                break
            if broker.now().time() >= datetime.strptime("15:10", "%H:%M").time() and state.position is None:
                break
            _maybe_enter(cfg, broker, notifier, out, state, account, closes)
            if state.working is not None:
                _poll_working(cfg, broker, notifier, out, state)
            if state.halt and state.position is None:
                break
            if state.done_for_day and state.position is None and state.working is None:
                break
            if _window_finished(broker, state, closes, grace):
                break
            _sleep_for(cfg, broker, state, closes)
        _write_report(cfg, out, day, calendar_status)
        return 0
    finally:
        try:
            broker.disconnect()
        except Exception:  # noqa: BLE001
            log.warning("disconnect failed", exc_info=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="spx_noon")
    parser.add_argument("--config", default=None)
    parser.add_argument("--mode", choices=["dry", "alerts", "paper", "live"], default=None)
    args = parser.parse_args(argv)
    overrides = {}
    if args.mode:
        overrides["mode"] = args.mode
    try:
        cfg = load_config(args.config, **overrides)
    except (SafetyError, ValueError, TypeError) as exc:
        print(f"refusing to start: {exc}")
        return 2
    _setup_logging(cfg)
    if cfg.broker == "ibkr":
        from .ib import IBBroker
        broker = IBBroker(cfg)
    elif cfg.broker == "tasty":
        from .tasty import TastyBroker
        broker = TastyBroker(cfg)
    else:
        print(f"refusing to start: no live broker for {cfg.broker}")
        return 2
    try:
        return run_session(cfg, broker)
    except SafetyError as exc:
        print(f"stopped: {exc}")
        return 2
