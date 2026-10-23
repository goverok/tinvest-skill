"""Доход портфеля: купоны и дивиденды за 12 мес, дивиденды внутри фондов (по индексам MCFTR/IMOEX), ожидаемый доход."""
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import events
import moex_iss
from common import fmt_money, md_table, money, parse_dt, today, warn
from model import Store

INCOME_OPS = {"OPERATION_TYPE_COUPON": "coupons", "OPERATION_TYPE_DIVIDEND": "dividends", "OPERATION_TYPE_DIVIDEND_TAX": "dividend_tax"}
# фонд -> (индекс полной доходности, индекс цены)
FUND_LOOKTHROUGH = {"TMOS@": ("MCFTR", "IMOEX"), "SBMX": ("MCFTR", "IMOEX")}


def received(ops: List[Dict[str, Any]], t0: date, days: int = 365) -> Dict[str, float]:
    """Суммы купонов/дивидендов/налога с дивидендов за окно (t0 - days, t0]; налог — модуль."""
    out = {k: 0.0 for k in INCOME_OPS.values()}
    t_from = t0 - timedelta(days=days)
    for o in ops:
        key = INCOME_OPS.get(o.get("type", ""))
        if not key or o.get("state") != "OPERATION_STATE_EXECUTED":
            continue
        dt = parse_dt(o.get("date"))
        if not dt or not (t_from < dt.date() <= t0):
            continue
        cur = (o.get("payment") or {}).get("currency", "rub")
        if cur != "rub":
            warn(f"Доход в валюте {cur} ({key}) пропущен: учитываются только рубли")
            continue
        out[key] += -money(o.get("payment")) if key == "dividend_tax" else money(o.get("payment"))
    return out


def _ratio_on(tr_rows: List[Dict[str, Any]], px_rows: List[Dict[str, Any]], d: date) -> Optional[float]:
    """TR/PX на последнюю дату ≤ d, присутствующую в обоих рядах."""
    px = {r["date"]: r["close"] for r in px_rows}
    for r in sorted(tr_rows, key=lambda r: r["date"], reverse=True):
        if r["date"] <= d.isoformat() and r["date"] in px and r["close"] and px[r["date"]]:
            return r["close"] / px[r["date"]]
    return None


def index_div_yield(tr_rows: List[Dict[str, Any]], px_rows: List[Dict[str, Any]], t0: date, days: int = 365) -> Optional[float]:
    """Дивидендная доходность индекса за окно: (TR/PX на t0) / (TR/PX на t0 - days) - 1."""
    a = _ratio_on(tr_rows, px_rows, t0)
    b = _ratio_on(tr_rows, px_rows, t0 - timedelta(days=days))
    if a is None or b is None:
        return None
    return a / b - 1


def lookthrough(positions: List[Dict[str, Any]], dy_by_ticker: Dict[str, Optional[float]]) -> Tuple[float, List[str]]:
    """Дивиденды внутри фондов: стоимость позиции × дивдоходность индекса; тикеры без данных — отдельно."""
    total, missing = 0.0, []
    for p in positions:
        if p.get("ticker") not in FUND_LOOKTHROUGH:
            continue
        dy = dy_by_ticker.get(p["ticker"])
        if dy is None:
            missing.append(p["ticker"])
        else:
            total += (p.get("value_rub") or 0.0) * dy
    return total, missing


def expected(store: Store, acc_id: str, t0: date, received_12m: Dict[str, float], funds_12m: float) -> Dict[str, float]:
    coupons = sum(i.get("total_rub") or 0.0 for i in events.collect(store, acc_id, 365) if i["kind"] == "купон")
    divs = received_12m["dividends"]
    return {"coupons": coupons, "dividends": divs, "funds": funds_12m, "total": coupons + divs + funds_12m}


def load_indices() -> Dict[str, List[Dict[str, Any]]]:
    return {"MCFTR": moex_iss.load_index("MCFTR"), "IMOEX": moex_iss.load_index("IMOEX")}


def build(store: Store, acc_id: str, indices: Dict[str, List[Dict[str, Any]]]) -> Tuple[str, Dict[str, Any]]:
    t0 = today()
    rec = received(store.operations(acc_id), t0)
    positions = store.valued_positions(acc_id)
    dy = {t: index_div_yield(indices.get(tr, []), indices.get(px, []), t0) for t, (tr, px) in FUND_LOOKTHROUGH.items()}
    funds, missing = lookthrough(positions, dy)
    exp = expected(store, acc_id, t0, rec, funds)
    rows = [["Купоны", fmt_money(rec["coupons"]), "—", fmt_money(exp["coupons"])],
            ["Дивиденды (за вычетом налога)", fmt_money(rec["dividends"] - rec["dividend_tax"]), "—", fmt_money(exp["dividends"] - rec["dividend_tax"])],
            ["Дивиденды внутри фондов", "—", fmt_money(funds), fmt_money(exp["funds"])]]
    total_rec = rec["coupons"] + rec["dividends"] - rec["dividend_tax"]
    rows.append(["**Итого**", f"**{fmt_money(total_rec)}**", f"**{fmt_money(funds)}**", f"**{fmt_money(exp['total'] - rec['dividend_tax'])}**"])
    out = ["### Доход портфеля",
           md_table(["", "Получено за 12 мес", "Внутри фондов", "Ожидается 12 мес"], rows),
           "_Внутри фондов — по текущей стоимости позиции (средней за год в данных нет) и дивдоходности индекса MCFTR/IMOEX; ожидаемые купоны — по календарю выплат на 365 дн., дивиденды — как получено за год._"]
    if missing:
        out.append(f"⚠ Нет данных индексов для: {', '.join(missing)} — доход внутри этих фондов не учтён.")
    data = {"received": rec, "funds": funds, "funds_missing": missing, "expected": exp, "total_12m": total_rec + funds}
    return "\n\n".join(out), data


def brief_line(data: Dict[str, Any]) -> str:
    rec = data["received"]
    exp = data["expected"]["total"] - rec["dividend_tax"]
    funds = "внутри фондов: нет данных индексов" if data["funds_missing"] else f"из них внутри фондов {fmt_money(data['funds'])}"
    return f"Доход за 12 мес: {fmt_money(data['total_12m'])} ({funds}), ожидается {fmt_money(exp)}"
