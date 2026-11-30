"""HTML report of a research run. Shows only development-period walk-forward OOS results (holdout untouched)."""
from __future__ import annotations

import html
import json
from pathlib import Path


def _cell(v) -> str:
    if isinstance(v, (list, dict)):
        v = json.dumps(v)
    return html.escape("" if v is None else str(v))


def _table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "<p><em>none</em></p>"
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = "".join("<tr" + (' class="ok"' if r.get("passed") is True else "") + ">" +
                   "".join(f"<td>{_cell(r.get(c))}</td>" for c in cols) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def build_research_report(meta: dict, results: list[dict], selection: dict, out: Path) -> Path:
    rows = []
    for r in sorted(results, key=lambda r: (r["oos"]["expectancy_r"] is None, -(r["oos"]["expectancy_r"] or 0))):
        o, st, nf = r["oos"], r["stress"], r["news_filter"] or {}
        rows.append({"dataset": r["dataset"], "family": r["family"], "passed": r["passed"], "oos_trades": o["trades"],
                     "win_rate": o["win_rate"], "expectancy_R": o["expectancy_r"], "PF": o["profit_factor"],
                     "return_%": o["return_percent"], "max_DD_%": o["max_dd_percent"], "sharpe": o["sharpe_annual"],
                     "CI95_exp": o["ci95_expectancy"], "stress_exp_R": st["expectancy_r"],
                     "news_filter_exp_R": nf.get("expectancy_r"),
                     "regime_filter_exp_R": (r.get("regime_filter") or {}).get("expectancy_r"),
                     "no_abnormal_vol_exp_R": (r.get("abnormal_block") or {}).get("expectancy_r"), "gate_failures": "; ".join(r["gate_failures"])})
    sel = [{"symbol": k, "status": v["status"], "timeframe": v["timeframe"], "candidate": v["candidate"],
            "oos_trades": v["oos"]["trades"], "expectancy_R": v["oos"]["expectancy_r"], "PF": v["oos"]["profit_factor"]}
           for k, vs in selection.items() for v in vs]
    win_rows = [{"dataset": r["dataset"], **w} for r in results if r["family"] == "AUTO" for w in r["windows"]]
    reg_rows = [{"dataset": r["dataset"], "family": r["family"], "regime": k, **v}
                for r in results if r["family"] in ("AUTO", "ml_ensemble") for k, v in sorted((r.get("by_regime") or {}).items())]
    by_ds = {}
    for r in results:
        by_ds.setdefault(r["dataset"], {})[r["family"]] = r["oos"]["expectancy_r"]
    ml_rows = [{"dataset": r["dataset"], "model": r["family"], "oos_trades": r["oos"]["trades"],
                "expectancy_R": r["oos"]["expectancy_r"], "MA_baseline_R": by_ds[r["dataset"]].get("ma_crossover"),
                "AUTO_rules_R": by_ds[r["dataset"]].get("AUTO"), "ECE_long": r["calibration"]["ece_long"],
                "ECE_short": r["calibration"]["ece_short"], "brier_long": r["calibration"]["brier_long"],
                "base_rate_long": r["calibration"]["base_rate_long"], "model_id": r.get("model_id")}
               for r in results if r.get("calibration")]
    body = f"""
<p class="warn">Walk-forward out-of-sample results on the development period only. The final {html.escape(str(meta['datasets'][0]['holdout_start'] if meta['datasets'] else ''))}+
holdout was NOT used. {meta['trials_total']} candidate configurations were tested in this run (multiple testing:
the best of many trials is expected to look good by chance). No result here is proof of future profitability.</p>
<h2>Live / paper selection</h2>{_table(sel, ['symbol', 'status', 'timeframe', 'candidate', 'oos_trades', 'expectancy_R', 'PF'])}
<h2>Strategy comparison (OOS, after costs; stress = x{html.escape(str(meta.get('stress_cost_multiplier', '?')))} costs)</h2>
{_table(rows, ['dataset', 'family', 'passed', 'oos_trades', 'win_rate', 'expectancy_R', 'PF', 'return_%', 'max_DD_%', 'sharpe', 'CI95_exp', 'stress_exp_R', 'news_filter_exp_R', 'regime_filter_exp_R', 'no_abnormal_vol_exp_R', 'gate_failures'])}
<h2>ML models vs rule baselines (walk-forward OOS; ECE = expected calibration error of predicted P(R&gt;0))</h2>
{_table(ml_rows, ['dataset', 'model', 'oos_trades', 'expectancy_R', 'MA_baseline_R', 'AUTO_rules_R', 'ECE_long', 'ECE_short', 'brier_long', 'base_rate_long', 'model_id']) if ml_rows else '<p>ML disabled.</p>'}
<h2>Performance by market regime (OOS, regime of the decision bar; regime_filter_exp_R above = regimes learned
in-sample per window, applied to the test window)</h2>
{_table(reg_rows, ['dataset', 'family', 'regime', 'trades', 'expectancy_r'])}
<h2>Walk-forward choices (AUTO = best of all families per window)</h2>
{_table(win_rows, ['dataset', 'train', 'test', 'candidate', 'train_expectancy_r'])}
<h2>Run</h2><pre>{html.escape(json.dumps(meta, indent=1, default=str))}</pre>"""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"""<!doctype html><html><head><meta charset="utf-8"><title>Research {html.escape(meta['run_id'])}</title>
<style>body{{font:14px system-ui,sans-serif;margin:2em;color:#222}}table{{border-collapse:collapse;margin-bottom:1.5em}}
td,th{{border:1px solid #ccc;padding:3px 6px;font-size:12px;text-align:left}}th{{background:#f3f3f3}}
tr.ok td{{background:#e8f6e8}}.warn{{background:#fff6e0;padding:.6em;border:1px solid #e8c66a}}</style></head>
<body><h1>Forex AI Trader - research run {html.escape(meta['run_id'])}</h1>{body}</body></html>""")
    return out
