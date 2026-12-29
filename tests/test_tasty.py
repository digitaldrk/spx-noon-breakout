"""Tastytrade broker: config defaults, credential split, and order locks."""
import asyncio
import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from spx_noon.config import (
    MISSING_BROKER,
    VALID_BROKERS,
    Config,
    SafetyError,
    load_config,
    resolve_broker,
)
from spx_noon.guard import GuardError
from spx_noon.runner import _quote_stale, _tasty_account
from spx_noon.strategy import OptQuote
from spx_noon.tasty import (
    CERT_HOST,
    PROD_HOST,
    TastyBroker,
    _pace_symbols,
    _pad_occ,
    build_vertical_order,
    candles_to_bars,
    session_host,
)

from test_rules import levels, today_call_bars
from test_session import _quotes

ROOT_LEGS = [
    ("SPXW  261028C06950000", 1),
    ("SPXW  261028C06980000", -1),
]
REF = "SPXNOON-20261028-1"


class _URL:
    def __init__(self, host):
        self.host = host


class _Client:
    def __init__(self, host):
        self.base_url = _URL(host)


class Sess:
    def __init__(self, host, is_test, *, client_host=None, label=None):
        self.is_test = is_test
        self.host = label if label is not None else host
        if client_host is not None:
            self._client = _Client(client_host)


class _Order:
    def __init__(self, status, price=-11.8):
        self.status = status
        self.price = price

    def average_fill_price(self):
        if self.status != "Filled":
            raise RuntimeError("no fills")
        return self.price


class Transport:
    def __init__(self):
        self.placed = []
        self.replaced = []
        self.cancelled = []
        self.sessions = []
        self.accounts = ["5WT12345"]
        self.orders = {}
        self._n = 1000

    def place_order(self, session, payload):
        self.sessions.append(session)
        self.placed.append(payload)
        self._n += 1
        oid = str(self._n)
        self.orders[oid] = _Order("Live")
        return oid

    def replace_order(self, session, old, payload):
        self.sessions.append(session)
        self.replaced.append((old, payload))
        self._n += 1
        oid = str(self._n)
        self.orders[oid] = _Order("Live")
        return oid

    def cancel_order(self, session, oid):
        self.sessions.append(session)
        self.cancelled.append(oid)
        self.orders[str(oid)] = _Order("Cancelled")

    def get_order(self, session, oid):
        self.sessions.append(session)
        return self.orders[str(oid)]

    def preview_order(self, session, payload):
        self.sessions.append(session)
        return {"ok": True, "rejects": [], "warnings": []}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _pair(data="production", orders="sandbox"):
    data_s = Sess(PROD_HOST if data == "production" else CERT_HOST, is_test=data == "sandbox")
    order_s = Sess(CERT_HOST if orders == "sandbox" else PROD_HOST, is_test=orders == "sandbox")
    return data_s, order_s


def _broker(tmp_path, *, orders="sandbox", data="production", mode="live", cap=12.10, transport=None):
    cfg = Config(
        broker="tasty", mode=mode, tasty_data=data, tasty_orders=orders,
        base_dir=str(tmp_path), max_orders_per_min=10,
    )
    cfg.ensure_dirs()
    data_s, order_s = _pair(data, orders)
    transport = transport or Transport()
    broker = TastyBroker(
        cfg, data_session=data_s, order_session=order_s, transport=transport, clock=Clock(),
    )
    broker.connect()
    if mode == "live":
        broker.approve_ticket("N120000", cap)
    return broker, transport


def test_one_broker_name_each_and_a_missing_broker_is_refused(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"mode": "dry", "base_dir": str(tmp_path)}))
    assert VALID_BROKERS == ("ibkr", "tasty")
    for asked in ("tasty", "  TASTY  ", "Tasty"):
        assert resolve_broker(asked) == "tasty"
    for asked in ("ibkr", "  IBKR  ", "Ibkr"):
        assert resolve_broker(asked) == "ibkr"
    assert load_config(path, broker="  TASTY  ").broker == "tasty"
    assert Config(broker="  SIM  ", mode="dry").broker == "sim"   # internal, tests only
    # no broker key in the file and no override: one message, from either gate
    for missing in ("", None, "   "):
        with pytest.raises(SafetyError) as caught:
            resolve_broker(missing)
        assert str(caught.value) == MISSING_BROKER
    with pytest.raises(SafetyError) as caught:
        load_config(path)
    assert str(caught.value) == MISSING_BROKER
    assert MISSING_BROKER == "broker must be set in config.json: ibkr or tasty"
    with pytest.raises(SafetyError, match="unknown broker 'nope'"):
        resolve_broker("nope")


def test_config_defaults_and_rejects_a_mismatch(tmp_path):
    cfg = Config(broker="tasty", mode="dry", base_dir=str(tmp_path))
    assert cfg.tasty_data == "production"
    assert cfg.tasty_orders == "sandbox"
    assert cfg.real_money is False
    assert cfg.sends_orders() is False
    live = Config(broker="tasty", mode="live", base_dir=str(tmp_path))
    assert live.live and live.sends_orders()
    real = Config(broker="tasty", mode="live", tasty_data="production", tasty_orders="production",
                  base_dir=str(tmp_path))
    assert real.real_money is True
    with pytest.raises(SafetyError, match="tasty_data"):
        Config(broker="tasty", mode="dry", tasty_data="sandbox", tasty_orders="production").validate()
    with pytest.raises(SafetyError):
        Config(broker="tasty", mode="dry", max_orders_per_min=11).validate()
    path = tmp_path / "bare.json"
    path.write_text('{"mode": "dry", "broker": "ibkr"}')
    assert load_config(path).broker == "ibkr"              # the file names it
    loaded = load_config(path, broker="tasty")             # an override wins
    assert loaded.broker == "tasty"
    assert loaded.tasty_orders == "sandbox"
    assert loaded.tasty_data == "production"


def test_vertical_price_and_candle_bars():
    opened = build_vertical_order(ROOT_LEGS, "BUY", 1, 12.1, tif="DAY")
    assert opened["price"] == -12.1
    assert opened["price-effect"] == "Debit"
    assert opened["time-in-force"] == "Day"
    assert opened["legs"][0]["action"] == "Buy to Open"
    assert opened["legs"][1]["action"] == "Sell to Open"
    closed = build_vertical_order(ROOT_LEGS, "SELL", 1, 15.7, tif="GTC")
    assert closed["price"] == 15.7
    assert closed["price-effect"] == "Credit"
    assert closed["time-in-force"] == "GTC"
    assert closed["legs"][0]["action"] == "Sell to Close"
    assert closed["legs"][1]["action"] == "Buy to Close"
    assert _pad_occ("SPXW  251104C07000000") == "SPXW  251104C07000000"
    assert _pad_occ("SPXW251104C07000000") == "SPXW  251104C07000000"

    class _Candle:
        def __init__(self, moment):
            self.time = int(moment.timestamp() * 1000)
            self.open = self.high = self.low = self.close = 10
            self.volume = 1

    regular = _Candle(datetime(2026, 10, 28, 14, 30, tzinfo=timezone.utc))
    early = _Candle(datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc))
    bars = candles_to_bars([regular, early])
    assert len(bars) == 1
    assert bars[0].t.hour == 10 and bars[0].t.minute == 30


def test_client_host_beats_a_spoofed_label():
    session = Sess(PROD_HOST, is_test=True, client_host=CERT_HOST, label=PROD_HOST)
    assert session_host(session) == CERT_HOST
    assert session.host == PROD_HOST


def test_missing_prod_creds_do_not_fall_back(monkeypatch, tmp_path):
    for name in (
        "TASTYTRADE_PROD_CLIENT_SECRET", "TASTYTRADE_PROD_REFRESH_TOKEN",
        "TASTYTRADE_SANDBOX_CLIENT_SECRET", "TASTYTRADE_SANDBOX_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TASTYTRADE_SANDBOX_CLIENT_SECRET", "sb-secret-value")
    monkeypatch.setenv("TASTYTRADE_SANDBOX_REFRESH_TOKEN", "sb-refresh-value")
    monkeypatch.setenv("TASTYTRADE_CRED_DIR", str(tmp_path / "empty-secrets"))
    opened = []

    def factory(secret, refresh, is_test):
        opened.append(is_test)
        return Sess(CERT_HOST if is_test else PROD_HOST, is_test=is_test)

    cfg = Config(broker="tasty", mode="dry", base_dir=str(tmp_path))
    broker = TastyBroker(cfg, session_factory=factory)
    with pytest.raises(SafetyError, match="production"):
        broker.connect()
    assert opened == []


def test_sandbox_orders_load_sandbox_creds_only(monkeypatch, tmp_path):
    for name in (
        "TASTYTRADE_PROD_CLIENT_SECRET", "TASTYTRADE_PROD_REFRESH_TOKEN",
        "TASTYTRADE_SANDBOX_CLIENT_SECRET", "TASTYTRADE_SANDBOX_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "secrets"
    folder.mkdir()
    (folder / ".prod_secret").write_text("file-prod-secret\n")
    (folder / ".prod_refresh").write_text("file-prod-refresh\n")
    (folder / ".sb_secret").write_text("file-sb-secret\n")
    (folder / ".sb_refresh").write_text("file-sb-refresh\n")
    monkeypatch.setenv("TASTYTRADE_CRED_DIR", str(folder))
    opened = []

    def factory(secret, refresh, is_test):
        opened.append((secret, refresh, is_test))
        host = CERT_HOST if is_test else PROD_HOST
        return Sess(host, is_test=is_test)

    cfg = Config(broker="tasty", mode="dry", base_dir=str(tmp_path / "home"))
    broker = TastyBroker(cfg, session_factory=factory)
    broker.connect()
    assert opened[0] == ("file-prod-secret", "file-prod-refresh", False)
    assert opened[1] == ("file-sb-secret", "file-sb-refresh", True)
    assert broker.data_session is not broker.order_session
    assert broker.safety_banner() == f"DATA={PROD_HOST} ORDERS={CERT_HOST} REAL MONEY=NO"
    text = json.dumps(opened)
    assert "file-prod-secret" not in broker.safety_banner()
    assert text  # creds stayed in the factory log, not the banner


def test_the_session_announce_is_the_banner(tmp_path, capsys):
    """The announce line is the two hosts and the real-money flag."""
    banner = f"DATA={PROD_HOST} ORDERS={CERT_HOST} REAL MONEY=NO"
    cfg = Config(broker="tasty", mode="live", base_dir=str(tmp_path), max_orders_per_min=10)
    cfg.validate()
    cfg.ensure_dirs()
    data_s, order_s = _pair()
    broker = TastyBroker(cfg, data_session=data_s, order_session=order_s,
                         transport=Transport(), clock=Clock())
    broker.connect()
    printed = capsys.readouterr().out
    assert broker.safety_banner() == banner
    assert printed.strip() == banner
    assert "PLAN" not in printed


def test_identical_creds_cannot_drive_sandbox_orders(monkeypatch, tmp_path):
    monkeypatch.setenv("TASTYTRADE_PROD_CLIENT_SECRET", "same-secret")
    monkeypatch.setenv("TASTYTRADE_PROD_REFRESH_TOKEN", "same-refresh")
    monkeypatch.setenv("TASTYTRADE_SANDBOX_CLIENT_SECRET", "same-secret")
    monkeypatch.setenv("TASTYTRADE_SANDBOX_REFRESH_TOKEN", "same-refresh")
    monkeypatch.setenv("TASTYTRADE_CRED_DIR", str(tmp_path / "none"))
    cfg = Config(broker="tasty", mode="dry", base_dir=str(tmp_path))
    broker = TastyBroker(cfg, session_factory=lambda *a, **k: Sess(PROD_HOST, False))
    with pytest.raises(SafetyError, match="sandbox orders"):
        broker.connect()


def test_live_refuses_without_a_cap_and_writes_the_order_log(tmp_path):
    transport = Transport()
    cfg = Config(broker="tasty", mode="live", base_dir=str(tmp_path))
    cfg.ensure_dirs()
    data_s, order_s = _pair()
    broker = TastyBroker(cfg, data_session=data_s, order_session=order_s, transport=transport, clock=Clock())
    broker.connect()
    with pytest.raises((GuardError, SafetyError)):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    assert transport.placed == []
    broker.approve_ticket("N120000", 12.10)
    with pytest.raises(GuardError, match="cap"):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.30, "5WT12345", REF)
    order_id = broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    assert order_id == "1001"
    assert transport.sessions == [broker.order_session]
    assert transport.sessions[0] is not broker.data_session
    assert transport.placed[0]["price-effect"] == "Debit"
    saved = json.loads(broker.store_path.read_text())
    assert broker.store_path.name == f"tt_orders-{broker.today.isoformat()}.json"
    assert saved["orders"][order_id]["host"] == CERT_HOST
    assert saved["orders"][order_id]["real_money"] is False
    blob = broker.store_path.read_text()
    assert "secret" not in blob.lower()
    assert "refresh" not in blob.lower()


def test_data_session_and_wrong_host_abort_before_the_order(tmp_path):
    broker, transport = _broker(tmp_path / "same")
    broker.order_session = broker.data_session
    with pytest.raises(SafetyError, match="data session"):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    assert transport.placed == []

    broker, transport = _broker(tmp_path / "spoof")
    order_id = broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    broker.order_session = Sess(CERT_HOST, is_test=True, client_host=PROD_HOST, label=CERT_HOST)
    with pytest.raises(SafetyError, match="api.tastyworks.com"):
        broker.replace_combo(order_id, 12.05)
    assert transport.replaced == []

    prod, transport = _broker(tmp_path / "prod", data="production", orders="production")
    assert prod.safety_banner() == f"DATA={PROD_HOST} ORDERS={PROD_HOST} REAL MONEY=YES"
    order_id = prod.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    prod.order_session = Sess(PROD_HOST, is_test=False, client_host=CERT_HOST, label=PROD_HOST)
    with pytest.raises(SafetyError, match="production order"):
        prod.cancel(order_id)
    prod.order_session = prod.data_session
    with pytest.raises(SafetyError, match="data session"):
        prod.cancel(order_id)
    assert transport.cancelled == []


def test_rate_limit_counts_place_replace_and_cancel(tmp_path):
    broker, transport = _broker(tmp_path)
    first = broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    for i in range(8):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", f"SPXNOON-20261028-{i}")
    broker.clock.t += 16
    broker.replace_combo(first, 12.05)
    with pytest.raises(GuardError, match="rate"):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", "SPXNOON-20261028-over")
    assert len(transport.placed) == 9
    assert len(transport.replaced) == 1
    with pytest.raises(GuardError, match="rate"):
        broker.cancel(first)
    assert transport.cancelled == []


def test_dry_and_modify_do_not_send(tmp_path):
    broker, transport = _broker(tmp_path, mode="dry")
    with pytest.raises(SafetyError):
        broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, "5WT12345", REF)
    with pytest.raises(SafetyError, match="chase"):
        broker.modify_combo("1", 12.0)
    assert transport.placed == []


SELECTED = "5WT90396"
OTHER = "5WT11111"


class _Answered:
    """The order id ``place_combo`` reads off a placed order."""

    def __init__(self, oid):
        self.id = oid


class _Reply:
    """What ``Account.place_order`` hands back. Preview reads ``errors`` and
    ``warnings``; place reads ``order.id``."""

    def __init__(self, oid="2001"):
        self.errors = []
        self.warnings = []
        self.order = _Answered(oid)


class _Acct:
    """Stand-in for ``tastytrade.account.Account``. Records each ``dry_run``."""

    def __init__(self, number):
        self.account_number = number
        self.calls = []

    async def place_order(self, session, order, dry_run=False):
        self.calls.append(dry_run)
        return _Reply()


def _seeded(tmp_path, numbers, monkeypatch):
    """Live broker on the hosted path: no transport, so preview and place both go
    through ``_transmit`` / ``_account_for``. The account objects are seeded, so
    ``_fetch_accounts`` never runs and the tastytrade SDK is never imported."""
    monkeypatch.setattr("spx_noon.tasty._limit_order", lambda payload: ("limit", payload))
    cfg = Config(broker="tasty", mode="live", base_dir=str(tmp_path), max_orders_per_min=10)
    cfg.ensure_dirs()
    data_s, order_s = _pair()
    broker = TastyBroker(cfg, data_session=data_s, order_session=order_s, clock=Clock())
    accounts = {number: _Acct(number) for number in numbers}
    broker._account_objs = dict(accounts)
    broker.approve_ticket("N120000", 12.10)
    return broker, accounts


def test_preview_uses_the_account_place_will_use_on_a_two_account_session(tmp_path, monkeypatch):
    broker, accounts = _seeded(tmp_path, (SELECTED, OTHER), monkeypatch)
    try:
        # The hosted bug: two accounts and no account named has no default.
        with pytest.raises(SafetyError, match="account None is not on the order session"):
            broker.preview_combo(ROOT_LEGS, "BUY", 1, 12.10, tif="DAY")
        preview = broker.preview_combo(ROOT_LEGS, "BUY", 1, 12.10, tif="DAY", account=SELECTED)
        assert preview["ok"] is True and preview["rejects"] == []
        assert broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, SELECTED, REF) == "2001"
    finally:
        broker.disconnect()
    assert accounts[SELECTED].calls == [True, False]  # preview is a dry run, place is not
    assert accounts[OTHER].calls == []


def test_the_runner_names_the_account_at_preview_not_only_at_place(tmp_path):
    """The hosted path: whatever the runner resolved has to reach preview too,
    or a multi-account session skips the entry before place_combo is reached."""
    from zoneinfo import ZoneInfo

    from spx_noon.broker import SimBroker
    from spx_noon.logbook import Outputs
    from spx_noon.notify import Notifier
    from spx_noon.runner import _State, _maybe_enter

    class _Recorder(SimBroker):
        """Base preview behavior, plus the account the runner asked it to preview."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.previewed = []

        def preview_combo(self, legs, action, qty, limit, tif="DAY", account=None):
            self.previewed.append(account)
            return super().preview_combo(legs, action, qty, limit, tif, account)

    et = ZoneInfo("America/New_York")
    cfg = Config(broker="tasty", mode="live", base_dir=str(tmp_path),
                 decision_grace_s=90, loop_interval_s=60)
    cfg.ensure_dirs()
    noon = datetime(2026, 10, 28, 12, 0, tzinfo=et)
    broker = _Recorder(noon, levels()[0] + today_call_bars(), _quotes("target"), spot=7000)
    _maybe_enter(
        cfg, broker, Notifier(tmp_path / "logs"),
        Outputs(cfg.state_dir), _State(), SELECTED, [noon],
    )
    buys = [order for order in broker.placed if order["action"] == "BUY"]
    assert len(buys) == 1
    assert broker.previewed == [SELECTED]
    assert buys[0]["account"] == SELECTED


def test_a_one_account_session_previews_with_the_account_omitted_or_blank(tmp_path, monkeypatch):
    broker, accounts = _seeded(tmp_path, (SELECTED,), monkeypatch)
    only = accounts[SELECTED]
    try:
        assert broker.preview_combo(ROOT_LEGS, "BUY", 1, 12.10, tif="DAY")["ok"] is True
        # A blank broker_account resolves to the only account; preview uses that one.
        resolved = _tasty_account("", [SELECTED])
        assert resolved == SELECTED
        assert broker.preview_combo(ROOT_LEGS, "BUY", 1, 12.10, tif="DAY",
                                    account=resolved)["ok"] is True
        assert broker.place_combo(ROOT_LEGS, "BUY", 1, 12.10, resolved, REF) == "2001"
    finally:
        broker.disconnect()
    assert only.calls == [True, True, False]
    # Blank plus two accounts still stops at the picker, before any order.
    with pytest.raises(SafetyError, match="more than one account"):
        _tasty_account("", [SELECTED, OTHER])


def test_tasty_live_auto_approves_without_a_prompt(tmp_path):
    from zoneinfo import ZoneInfo

    from spx_noon.broker import SimBroker
    from spx_noon.logbook import Outputs
    from spx_noon.notify import Notifier
    from spx_noon.runner import _State, _maybe_enter

    et = ZoneInfo("America/New_York")

    cfg = Config(
        broker="tasty", mode="live", base_dir=str(tmp_path),
        decision_grace_s=90, loop_interval_s=60,
    )
    cfg.ensure_dirs()
    noon = datetime(2026, 10, 28, 12, 0, tzinfo=et)
    broker = SimBroker(noon, levels()[0] + today_call_bars(), _quotes("target"), spot=7000)
    state = _State()
    # _maybe_enter takes no approver: there is nothing a human could be asked
    _maybe_enter(
        cfg, broker, Notifier(tmp_path / "logs"),
        Outputs(cfg.state_dir), state, "5WT12345", [noon],
    )
    buys = [order for order in broker.placed if order["action"] == "BUY"]
    assert len(buys) == 1
    assert broker.approved
    assert max(broker.approved.values()) == pytest.approx(buys[0]["limit"])


# --------------------------------------------------------------------------
# _drain stamps a priced Quote with the local receive time. The exchange
# bid_time is ignored. No network and no tastytrade import.
# --------------------------------------------------------------------------

KEY = (6950.0, "C")
OCC = "SPXW  261028C06950000"
SYMBOL = ".SPXW261028C6950"
OLD_MS = int(datetime(2026, 10, 28, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)


class _Ev:
    """A dxFeed event. A field the SDK leaves off is simply absent here too."""

    def __init__(self, symbol, **fields):
        self.event_symbol = symbol
        for name, value in fields.items():
            setattr(self, name, value)


class _QuoteEv(_Ev):
    pass


class _GreeksEv(_Ev):
    pass


class _Streamer:
    """``get_event_nowait`` over one queue per event class, then None."""

    def __init__(self, quotes=(), greeks=()):
        self.queued = {_QuoteEv: list(quotes), _GreeksEv: list(greeks)}

    def get_event_nowait(self, cls):
        queue = self.queued.get(cls) or []
        return queue.pop(0) if queue else None


def _data_broker(tmp_path):
    """Two sessions, no transport: ``_drain`` merges into this broker's own book."""
    cfg = Config(broker="tasty", mode="dry", base_dir=str(tmp_path))
    data_s, order_s = _pair()
    return TastyBroker(cfg, data_session=data_s, order_session=order_s, clock=Clock())


# --------------------------------------------------------------------------
# Issue #57: pacing the tastytrade subscribe burst
# --------------------------------------------------------------------------

def _opt_book(strikes):
    book = {}
    for i, strike in enumerate(strikes):
        for right in ("C", "P"):
            book[(strike, right)] = {"occ": f"OCC{i}{right}", "streamer": f".SYM{i}{right}"}
    return book


def test_pace_symbols_caps_the_batch_nearest_spot_first():
    book = _opt_book([6990.0, 6995.0, 7000.0, 7005.0, 7010.0])
    want = set(book)
    symbols, remaining = _pace_symbols(want, book, set(), batch_size=4, spot=7000.0)
    assert len(symbols) == 4 and remaining == len(want) - 4
    assert symbols[0] == book[(7000.0, "C")]["streamer"]
    assert symbols[1] == book[(7000.0, "P")]["streamer"]


def test_pace_symbols_skips_what_is_already_subscribed():
    book = _opt_book([7000.0])
    want = set(book)
    already = {book[(7000.0, "C")]["streamer"]}
    symbols, remaining = _pace_symbols(want, book, already, batch_size=10, spot=7000.0)
    assert symbols == [book[(7000.0, "P")]["streamer"]]
    assert remaining == 0


def test_pace_symbols_sorts_by_strike_without_a_spot():
    book = _opt_book([7005.0, 6995.0])
    want = set(book)
    symbols, remaining = _pace_symbols(want, book, set(), batch_size=1, spot=None)
    assert symbols == [book[(6995.0, "C")]["streamer"]]
    assert remaining == 3


def test_pace_symbols_skips_a_key_missing_from_the_chain_book():
    want = {(7000.0, "C"), (7005.0, "C")}
    book = {(7000.0, "C"): {"occ": "OCC", "streamer": ".SYM"}}  # 7005 not qualified yet
    symbols, remaining = _pace_symbols(want, book, set(), batch_size=10, spot=7000.0)
    assert symbols == [".SYM"] and remaining == 0


class _DXSub:
    """Records every ``(event class name, symbols)`` handed to ``subscribe``."""

    def __init__(self):
        self.calls: list = []

    async def subscribe(self, cls, symbols):
        self.calls.append((getattr(cls, "__name__", str(cls)), list(symbols)))

    def get_event_nowait(self, cls):
        return None


class _DXCtx:
    def __init__(self, streamer):
        self._streamer = streamer

    async def __aenter__(self):
        return self._streamer

    async def __aexit__(self, *exc):
        return False


def test_feed_paces_new_symbols_across_iterations_not_one_subscribe_call(tmp_path, monkeypatch):
    """Platform parity: a wide reopen does not flush the whole ``_want`` delta
    into one tastytrade ``subscribe`` call either, the same as IBKR's capped
    ``qualifyContracts``/``reqMktData``."""
    broker = _data_broker(tmp_path)
    broker.cfg.option_batch_size = 2
    book = _opt_book([6990.0, 6995.0, 7000.0, 7005.0, 7010.0])
    broker._book = book
    broker._want = set(book)

    dx = _DXSub()
    monkeypatch.setattr("tastytrade.DXLinkStreamer", lambda session: _DXCtx(dx))

    async def _run():
        real_subscribe = dx.subscribe
        seen = {"quote_calls": 0}

        async def counting_subscribe(cls, symbols):
            await real_subscribe(cls, symbols)
            if getattr(cls, "__name__", "") == "Quote":
                seen["quote_calls"] += 1
                if seen["quote_calls"] >= 4:    # INDEX/VIX, then 3 paced batches
                    broker._stop = True

        dx.subscribe = counting_subscribe
        await broker._feed()

    asyncio.run(_run())

    quote_batches = [symbols for label, symbols in dx.calls if label == "Quote"]
    assert quote_batches[0] == ["SPX", "VIX"]
    option_batches = quote_batches[1:]
    assert option_batches and all(len(batch) <= 2 for batch in option_batches)
    assert sum(len(batch) for batch in option_batches) == 6       # 2+2+2, not all 10
    assert len(set().union(*option_batches)) == 6                 # no symbol sent twice


def test_quotes_pending_reflects_what_the_feed_has_not_sent_yet(tmp_path):
    """The runner gates a decision on this: Criterion 1 needs to know when
    the band is still paced-filling, same as the IBKR side's own signal."""
    broker = _data_broker(tmp_path)
    broker._book = _opt_book([7000.0, 7005.0])
    assert broker.quotes_pending() is False        # nothing wanted yet
    broker._want = set(broker._book)
    assert broker.quotes_pending() is True
    broker._subscribed = {meta["streamer"] for meta in broker._book.values()}
    assert broker.quotes_pending() is False


def _drained(tmp_path, quotes=(), greeks=(), seed=None):
    broker = _data_broker(tmp_path)
    broker._book = {KEY: {"occ": OCC, "streamer": SYMBOL}}
    if seed is not None:
        broker._quotes[KEY] = seed
    broker._drain(_Streamer(quotes, greeks), _QuoteEv, _GreeksEv)
    return broker._quotes.get(KEY)


def test_a_priced_quote_is_stamped_on_arrival_however_old_the_exchange_says(tmp_path):
    quote = _drained(tmp_path, quotes=[_QuoteEv(
        SYMBOL, bid_price=40.0, ask_price=40.2, bid_time=OLD_MS, event_time=OLD_MS)])
    now = datetime.now(ZoneInfo("America/New_York"))
    assert quote.bid == 40.0 and quote.ask == 40.2
    assert abs((now - quote.time).total_seconds()) < 5
    assert _quote_stale(quote, now) is False


def _seed(when):
    return OptQuote(bid=40.0, ask=40.2, delta=0.74, time=when, mdtype=1, con_id=OCC)


def test_a_price_less_quote_does_not_refresh_the_clock_or_the_prices(tmp_path):
    old = datetime(2026, 10, 28, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    quote = _drained(tmp_path, quotes=[_QuoteEv(
        SYMBOL, bid_price=None, ask_price=None, bid_time=OLD_MS)], seed=_seed(old))
    assert quote.time == old
    assert quote.bid == 40.0 and quote.ask == 40.2
    quote = _drained(tmp_path, quotes=[_QuoteEv(
        SYMBOL, bid_price=41.0, ask_price=None)], seed=_seed(old))
    assert quote.time > old and quote.bid == 41.0 and quote.ask == 40.2


def test_a_batch_of_events_for_one_symbol_is_merged_in_arrival_order(tmp_path):
    old = datetime(2026, 10, 28, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    quote = _drained(tmp_path, quotes=[
        _QuoteEv(SYMBOL, bid_price=41.0, ask_price=41.4, bid_time=OLD_MS),
        _QuoteEv(SYMBOL, bid_price=None, ask_price=None),
    ], seed=_seed(old))
    assert quote.bid == 41.0 and quote.ask == 41.4
    assert quote.time > old
    quote = _drained(tmp_path, quotes=[
        _QuoteEv(SYMBOL, bid_price=42.0, ask_price=None),
        _QuoteEv(SYMBOL, bid_price=None, ask_price=42.6),
    ])
    assert quote.bid == 42.0 and quote.ask == 42.6


def test_a_greeks_only_update_does_not_refresh_the_clock(tmp_path):
    old = datetime(2026, 10, 28, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    quote = _drained(tmp_path, greeks=[_GreeksEv(SYMBOL, delta=0.81, volatility=0.14)],
                     seed=_seed(old))
    assert quote.delta == 0.81 and quote.iv == 0.14
    assert quote.time == old
    assert _quote_stale(quote, datetime.now(ZoneInfo("America/New_York"))) is True


def test_error_text_redacts_secrets(tmp_path):
    broker, _transport = _broker(tmp_path, mode="dry")
    broker._secrets = ["sb-secret-value", "sb-refresh-value"]
    text = broker._redacted(RuntimeError(
        'refresh_token=sb-refresh-value client_secret: "sb-secret-value" Bearer abcdefghij'
    ))
    assert "sb-secret-value" not in text
    assert "sb-refresh-value" not in text
    assert "abcdefghij" not in text
    assert "[redacted]" in text


def test_secret_filenames_are_gitignored():
    text = (__import__("pathlib").Path(__file__).resolve().parent.parent / ".gitignore").read_text()
    for name in ("secrets/", ".sb_secret", ".sb_refresh", ".prod_secret", ".prod_refresh",
                 "sheets-service-account.json"):
        assert name in text
