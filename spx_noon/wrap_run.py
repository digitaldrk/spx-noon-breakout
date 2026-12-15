"""Read-only end-of-day note. It reads one trade book and writes a report.

``--book paper`` reads ``state/trades.csv`` and writes
``reports/wrap-<date>.md``. ``--book live`` reads ``state/trades-live.csv`` and
writes ``reports/wrap-live-<date>.md``. With no ``--book`` — which is what the
one 16:20 job passes — an IBKR live config uses the live book and everything
else uses paper.

It does not connect to a broker and it does not place, change, or cancel
orders, so ``--book live`` reads the live book from any loaded config.

After the markdown report is on disk it upserts one ``High Noon`` row for the
same date and the same book onto the Google Sheet Candle and Fly already share
(:mod:`spx_noon.sheetsink`). The report is written first and the sheet is never
allowed to take it down: a missing key, a bad credential, the Google packages
not being installed, and an API error are each one status line appended to the
report, printed, and an exit of 0. There is no flag to skip the sheet: the 16:20
job tries it on every run that has a tab to write to.

:func:`sheet_tab` picks the tab that row goes on: ``SPX_BRK_SHEETS_TAB``, else
``sheets_tab`` in the config, else ``Derek Comp`` on a local wrap. A hosted wrap
— one whose environment has ``DATA``, which is what the Render supervisor hands
its children — with no tab set writes no row at all rather than writing somebody
else's tab, and says so in the report and on stdout.
"""
from __future__ import annotations

import argparse
import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

from .config import SafetyError, load_config
from .logbook import Outputs
from .sheetsink import machine_tab, push_sheet, sheet_row

ET = ZoneInfo("America/New_York")

#: The tab, the same name Candle reads. The wrap child inherits it from the
#: supervisor's environment, the way it inherits the sheets credential; it is
#: never copied into a config file.
TAB_ENV = "SPX_BRK_SHEETS_TAB"

#: Hosted is this key being in the wrap's environment: ``render.yaml`` sets
#: ``DATA`` and ``Supervisor._spawn`` copies ``os.environ`` into the child.
#: ``run_wrap.sh`` and a local ``python -m spx_noon wrap`` do not set it. A blank
#: value still counts, the way ``service.env_data`` already treats one.
HOSTED_ENV = "DATA"

#: What a hosted wrap with no tab set reports instead of writing a row.
SKIP_STATUS = f"sheet row skipped: {TAB_ENV} is unset"


def sheet_tab(cfg, env=None) -> str | None:
    """The tab the row goes on, or ``None`` when the sheet is skipped.

    ``SPX_BRK_SHEETS_TAB`` wins over the config's ``sheets_tab``, and a present
    but blank variable counts as unset without falling back to the file: a
    present variable is the operator's answer either way, which is what Candle
    does. Only the ends are stripped — case and inner spaces belong to the tab
    title.

    With no tab from either place, a local wrap keeps :func:`machine_tab`'s
    ``Derek Comp`` and a hosted one gets ``None``: the point of the setting is
    that a Tod worker whose variable was never pasted must not write Derek's tab.
    """
    env = os.environ if env is None else env
    if TAB_ENV in env:
        chosen = str(env.get(TAB_ENV) or "").strip()
    else:
        chosen = str(getattr(cfg, "sheets_tab", "") or "").strip()
    if chosen:
        return chosen
    return None if HOSTED_ENV in env else machine_tab()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="spx_noon wrap")
    parser.add_argument("--config", default=None)
    parser.add_argument("--book", choices=["paper", "live"], default=None,
                        help="paper reads state/trades.csv; live reads state/trades-live.csv")
    parser.add_argument("--now", action="store_true", help="Write immediately instead of waiting for 16:20 ET")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (SafetyError, ValueError, TypeError) as exc:
        print(f"refusing to wrap: {exc}")
        return 2
    cfg.ensure_dirs()
    book = args.book or ("live" if cfg.ibkr_live else "paper")
    now = datetime.now(ET)
    if not args.now and now.time() < time(16, 0):
        print(f"Wrap waits until 16:00 ET (now {now:%H:%M}). Pass --now to write the log summary anyway.")
        return 0
    out = Outputs(cfg.state_dir, book=book)
    rows = out.read_trades(now.date())
    label = "wrap live" if book == "live" else "wrap"
    lines = [
        f"# Noon {label} {now.date().isoformat()}",
        "",
        f"Source: state/{out.trade_path().name}. This job does not send orders.",
        "",
    ]
    if not rows:
        lines.append("No rows for today.")
    for row in rows:
        lines.append(
            f"- {row.get('direction') or ''} {row.get('long_strike') or ''}/{row.get('short_strike') or ''} "
            f"{row.get('exit_reason') or ''} fill {row.get('fill_price') or 'n/a'} "
            f"exit {row.get('exit_fill') or 'n/a'} pnl {row.get('pnl') or 'n/a'} "
            f"slip/side {row.get('slippage_per_side') or 'n/a'}"
        )
    lines.append("")
    name = f"wrap-live-{now.date().isoformat()}.md" if book == "live" else f"wrap-{now.date().isoformat()}.md"
    path = cfg.reports_dir / name
    path.write_text("\n".join(lines) + "\n")
    print(f"wrote {path}")
    # The sheet comes after the report, and only ever adds to it. The row is this
    # book's day; the status line describes the sheet alone and repeats no trade.
    # A hosted wrap with no tab set skips the call rather than writing Derek Comp,
    # and that skip is a status line like any other sheet outcome: still exit 0.
    tab = sheet_tab(cfg)
    if tab is None:
        status = SKIP_STATUS
    else:
        status = push_sheet(cfg, tab, [sheet_row(now.date(), rows)])
    with path.open("a") as fh:
        fh.write(f"Sheet: {status}\n")
    print(status)
    return 0
