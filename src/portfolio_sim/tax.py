"""Indian FIFO tax-lot ledger & unrealized tax-loss harvesting (TLH) engine."""

from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

EQUITY_STCG_RATE = 0.20          # < 365 days (India equity)
EQUITY_LTCG_RATE = 0.125         # >= 365 days (India equity)
EQUITY_LTCG_EXEMPT_INR = 125000.0
DEBT_OTHER_RATE = 0.30           # Illustrative marginal slab rate


@dataclass
class TaxLot:
    qty: float
    unit_cost_inr: float
    buy_date: datetime.date
    day_index: int


def _parse_date(s: str) -> datetime.date:
    return datetime.date.fromisoformat(s[:10])


def compute_tax_report(
    db_path: str | pathlib.Path = "artifacts/portfolio.db",
    json_out: str | pathlib.Path | None = "artifacts/tax_report.json",
) -> dict[str, Any]:
    """Compute exact FIFO realized gains (STCG/LTCG) & unrealized TLH candidates."""
    conn = sqlite3.connect(pathlib.Path(db_path))
    conn.row_factory = sqlite3.Row
    try:
        asset_cls = {
            str(r["asset_id"]): (str(r["symbol"]), str(r["asset_class"]))
            for r in conn.execute("SELECT asset_id, symbol, asset_class FROM assets").fetchall()
        }
        clients = {
            str(r["client_id"]): str(r["profile_type"])
            for r in conn.execute("SELECT client_id, profile_type FROM clients ORDER BY client_id").fetchall()
        }
        max_day_row = conn.execute("SELECT MAX(day_index) FROM market_prices").fetchone()
        max_day = int(max_day_row[0]) if max_day_row and max_day_row[0] is not None else 0
        last_px = {
            str(r["asset_id"]): (float(r["close_price"]), str(r["trade_date"]))
            for r in conn.execute(
                "SELECT asset_id, close_price, trade_date FROM market_prices WHERE day_index = ?",
                (max_day,),
            ).fetchall()
        }
        trades = conn.execute(
            """
            SELECT trade_id, day_index, trade_date, client_id, asset_id,
                   side, quantity, exec_price, fee_inr, slippage_inr
            FROM trades
            ORDER BY trade_id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    lots: dict[tuple[str, str], deque[TaxLot]] = defaultdict(deque)
    eq_stcg: dict[str, float] = defaultdict(float)
    eq_ltcg: dict[str, float] = defaultdict(float)
    debt_gain: dict[str, float] = defaultdict(float)
    lots_closed = 0

    for t in trades:
        cid = str(t["client_id"])
        aid = str(t["asset_id"])
        side = str(t["side"])
        qty = float(t["quantity"])
        px = float(t["exec_price"])
        cost = float(t["fee_inr"]) + float(t["slippage_inr"])
        dt = _parse_date(str(t["trade_date"]))
        day_i = int(t["day_index"])
        _, acls = asset_cls.get(aid, (aid, "OTHER"))
        key = (cid, aid)

        if side == "BUY":
            eff_cost = px + (cost / max(qty, 1e-12))
            lots[key].append(TaxLot(qty=qty, unit_cost_inr=eff_cost, buy_date=dt, day_index=day_i))
        else:
            rem = qty
            eff_sale = px - (cost / max(qty, 1e-12))
            q = lots[key]
            while rem > 1e-9 and q:
                lot = q[0]
                take = min(rem, lot.qty)
                gain = take * (eff_sale - lot.unit_cost_inr)
                held_days = (dt - lot.buy_date).days
                if acls == "EQUITY":
                    if held_days >= 365:
                        eq_ltcg[cid] += gain
                    else:
                        eq_stcg[cid] += gain
                else:
                    debt_gain[cid] += gain
                lot.qty -= take
                rem -= take
                lots_closed += 1
                if lot.qty <= 1e-9:
                    q.popleft()

    # Unrealized TLH scanner across open FIFO lots at final trading day
    tlh_loss_by_client: dict[str, float] = defaultdict(float)
    tlh_shield_by_client: dict[str, float] = defaultdict(float)
    tlh_candidates: list[dict[str, Any]] = []
    open_lots_count = 0

    for (cid, aid), q in lots.items():
        if not q or aid not in last_px:
            continue
        cur_px, cur_dt_s = last_px[aid]
        cur_dt = _parse_date(cur_dt_s)
        sym, acls = asset_cls.get(aid, (aid, "OTHER"))
        for lot in q:
            if lot.qty <= 1e-6:
                continue
            open_lots_count += 1
            unrl = lot.qty * (cur_px - lot.unit_cost_inr)
            if unrl < -500.0:  # harvestable loss > INR 500
                held_days = (cur_dt - lot.buy_date).days
                rate = (
                    (EQUITY_LTCG_RATE if held_days >= 365 else EQUITY_STCG_RATE)
                    if acls == "EQUITY"
                    else DEBT_OTHER_RATE
                )
                shield = abs(unrl) * rate
                tlh_loss_by_client[cid] += abs(unrl)
                tlh_shield_by_client[cid] += shield
                tlh_candidates.append(
                    {
                        "client_id": cid,
                        "symbol": sym,
                        "asset_class": acls,
                        "qty": round(lot.qty, 2),
                        "held_days": held_days,
                        "unrealized_loss_inr": round(unrl, 2),
                        "est_tax_shield_inr": round(shield, 2),
                    }
                )

    tlh_candidates.sort(key=lambda x: x["est_tax_shield_inr"], reverse=True)

    per_client: list[dict[str, Any]] = []
    tot_stcg = tot_ltcg = tot_debt = tot_tax = tot_tlh_loss = tot_tlh_shield = 0.0
    for cid, prof in clients.items():
        st = eq_stcg[cid]
        lt = eq_ltcg[cid]
        db = debt_gain[cid]
        st_tax = max(0.0, st) * EQUITY_STCG_RATE
        lt_tax = max(0.0, lt - EQUITY_LTCG_EXEMPT_INR) * EQUITY_LTCG_RATE
        db_tax = max(0.0, db) * DEBT_OTHER_RATE
        gross_tax = st_tax + lt_tax + db_tax
        shield = min(gross_tax, tlh_shield_by_client[cid])
        per_client.append(
            {
                "client_id": cid,
                "profile": prof,
                "eq_stcg_inr": round(st, 0),
                "eq_ltcg_inr": round(lt, 0),
                "debt_gain_inr": round(db, 0),
                "est_tax_inr": round(gross_tax, 0),
                "tlh_loss_inr": round(tlh_loss_by_client[cid], 0),
                "tlh_tax_saved_inr": round(shield, 0),
            }
        )
        tot_stcg += st
        tot_ltcg += lt
        tot_debt += db
        tot_tax += gross_tax
        tot_tlh_loss += tlh_loss_by_client[cid]
        tot_tlh_shield += shield

    report = {
        "db_path": str(db_path),
        "clients": len(clients),
        "lots_closed": lots_closed,
        "open_lots": open_lots_count,
        "rules": {
            "equity_stcg_rate": EQUITY_STCG_RATE,
            "equity_ltcg_rate": EQUITY_LTCG_RATE,
            "equity_ltcg_exempt_inr": EQUITY_LTCG_EXEMPT_INR,
            "debt_slab_rate": DEBT_OTHER_RATE,
        },
        "fleet_totals": {
            "eq_stcg_inr": round(tot_stcg, 0),
            "eq_ltcg_inr": round(tot_ltcg, 0),
            "debt_gain_inr": round(tot_debt, 0),
            "gross_est_tax_inr": round(tot_tax, 0),
            "harvestable_loss_inr": round(tot_tlh_loss, 0),
            "est_tlh_tax_saved_inr": round(tot_tlh_shield, 0),
            "net_est_tax_after_tlh_inr": round(max(0.0, tot_tax - tot_tlh_shield), 0),
        },
        "top_tlh_candidates": tlh_candidates[:15],
        "per_client": per_client,
    }

    if json_out:
        out_p = pathlib.Path(json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")

    return report


def print_tax_report(rep: dict[str, Any]) -> None:
    ft = rep["fleet_totals"]
    print(f"\n=== MERIDIAN INDIAN FIFO TAX-LOT & TLH REPORT ({rep['clients']} clients) ===")
    print(f"  FIFO Lots Closed / Open : {rep['lots_closed']:,} / {rep['open_lots']:,}")
    print(f"  Equity STCG (<365d, 20%): INR {ft['eq_stcg_inr']:,.0f}")
    print(f"  Equity LTCG (>=365d)    : INR {ft['eq_ltcg_inr']:,.0f}  (12.5% above INR 1.25L/client)")
    print(f"  Debt / Other Gains (30%): INR {ft['debt_gain_inr']:,.0f}")
    print(f"  Gross Est. Tax Liability: INR {ft['gross_est_tax_inr']:,.0f}")
    print(f"  Harvestable Losses (TLH): INR {ft['harvestable_loss_inr']:,.0f}")
    print(f"  Est. Tax Saved via TLH  : INR {ft['est_tlh_tax_saved_inr']:,.0f}")
    print(f"  Net Est. Tax Post-TLH   : INR {ft['net_est_tax_after_tlh_inr']:,.0f}")
    top = rep["top_tlh_candidates"][:5]
    if top:
        print("\n  Top 5 Tax-Loss Harvesting Opportunities:")
        for c in top:
            print(
                f"    {c['client_id']} | {c['symbol']:10} ({c['asset_class']:9}) | "
                f"held {c['held_days']:3d}d | loss INR {c['unrealized_loss_inr']:,.0f} | "
                f"shield INR {c['est_tax_shield_inr']:,.0f}"
            )