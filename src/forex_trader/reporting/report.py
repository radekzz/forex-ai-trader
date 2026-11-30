"""Static HTML operational report. Demo-account results only; no backtest/validation data mixed in."""
from __future__ import annotations

import html
from pathlib import Path

from forex_trader.execution.paper import paper_stats
from forex_trader.persistence.db import Database
from forex_trader.timeutil import iso, utcnow


def _table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "<p><em>none</em></p>"
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(r.get(c, '')))}</td>" for c in cols) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def build_report(db: Database, out: Path) -> Path:
    acct = db.one("SELECT * FROM account_snapshots ORDER BY id DESC LIMIT 1")
    closed = db.query("SELECT * FROM positions WHERE status='CLOSED' ORDER BY close_time")
    wins = [p["profit"] for p in closed if (p["profit"] or 0) > 0]
    losses = [p["profit"] for p in closed if (p["profit"] or 0) <= 0]
    gp, gl = sum(wins), -sum(losses)
    summary = {
        "generated_at": iso(utcnow()),
        "account": f"{acct['login']} @ {acct['server']} ({acct['trade_mode']})" if acct else "no account data",
        "balance": acct["balance"] if acct else None, "equity": acct["equity"] if acct else None,
        "closed_trades": len(closed), "net_profit": round(gp - gl, 2), "gross_profit": round(gp, 2),
        "gross_loss": round(gl, 2), "profit_factor": round(gp / gl, 3) if gl > 0 else None,
        "win_rate": round(len(wins) / len(closed), 3) if closed else None,
    }
    sections = [
        ("Summary (DEMO ACCOUNT results - not backtest, not validated)", _table([summary], list(summary))),
        ("PAPER TRADING (virtual trades on live prices - not broker executions, not validated)",
         _table([paper_stats(db)], ["closed_trades", "win_rate", "total_r", "avg_r", "profit_factor", "est_pnl"]) +
         _table(db.query("SELECT * FROM paper_trades ORDER BY id DESC LIMIT 100"),
                ["symbol", "side", "status", "open_time", "open_price", "sl", "tp", "close_time", "close_price",
                 "exit_reason", "pnl_points", "r_multiple", "est_pnl"])),
        ("Historical datasets (data/historical)", _table(db.query("SELECT * FROM history_imports ORDER BY dataset"),
                                                         ["dataset", "ts", "rows", "first_bar", "last_bar", "issues"])),
        ("Smoke tests", _table(db.query("SELECT * FROM smoke_tests ORDER BY id DESC LIMIT 20"),
                               ["id", "armed_at", "signal_id", "status", "finished_at", "summary"])),
        ("Positions (project-owned)", _table(db.query("SELECT * FROM positions ORDER BY open_time DESC LIMIT 100"),
                                             ["position_id", "signal_id", "symbol", "side", "volume", "open_time", "open_price",
                                              "sl", "tp", "close_time", "close_price", "profit", "status"])),
        ("Execution reports", _table(db.query("SELECT * FROM execution_reports ORDER BY id DESC LIMIT 50"),
                                     ["ts", "signal_id", "phase", "status", "retcode", "position_id", "volume", "price", "sl", "tp", "profit", "message"])),
        ("Signals", _table(db.query("SELECT * FROM signals ORDER BY created_at DESC LIMIT 50"),
                           ["signal_id", "created_at", "symbol", "action", "kind", "sl_points", "tp_points", "status"])),
        ("Risk decisions", _table(db.query("SELECT * FROM risk_decisions ORDER BY id DESC LIMIT 50"),
                                  ["ts", "signal_id", "approved", "reasons"])),
        ("Strategy decisions (baseline MA crossover - technical baseline only)",
         _table(db.query("SELECT * FROM decisions ORDER BY id DESC LIMIT 50"), ["ts", "symbol", "bar_time", "action", "emitted", "reason"])),
        ("Errors", _table(db.query("SELECT * FROM errors ORDER BY id DESC LIMIT 50"), ["ts", "source", "message"])),
    ]
    body = "".join(f"<h2>{html.escape(t)}</h2>{c}" for t, c in sections)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"""<!doctype html><html><head><meta charset="utf-8"><title>Forex AI Trader report</title>
<style>body{{font:14px system-ui,sans-serif;margin:2em;color:#222}}table{{border-collapse:collapse;margin-bottom:1em}}
td,th{{border:1px solid #ccc;padding:3px 6px;font-size:12px;text-align:left}}th{{background:#f3f3f3}}</style></head>
<body><h1>Forex AI Trader - operational report</h1>{body}</body></html>""")
    return out
