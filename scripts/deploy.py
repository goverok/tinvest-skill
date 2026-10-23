"""План размещения новых денег по целевым долям (без продаж): targets.yaml + текущий портфель -> список покупок в лотах."""
import math
import re
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import bonds
import moex_iss
from common import fmt_money, md_table, read_json, today, warn
from finmath import allocate
from model import Store

EXIT_THRESHOLDS = [0.12, 0.11, 0.10]       # ключевая ставка, при которой ставка на ОФЗ частично фиксируется
EXIT_FRACTIONS = {1: 1 / 3, 2: 1 / 2, 3: 1.0}  # доля к продаже при 1, 2, 3 пройденных порогах
MATURING_DAYS = 365                        # гасящиеся (или с офертой) раньше — не продаём, они и так вернутся деньгами


def load_targets(path: Path) -> Dict[str, Any]:
    import yaml  # type: ignore
    cfg = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8")) or {}
    groups = cfg.get("groups") or []
    if not groups:
        raise ValueError(f"В {path} нет groups")
    for g in groups:
        g["name"] = str(g.get("name") or "группа")
        role = str(g.get("role") or "core").strip().lower()
        if role not in ("bet", "core"):
            warn(f"Группа {g['name']}: role {role!r} неизвестна (нужно bet или core), считаю core")
            role = "core"
        g["role"] = role
        g["weight"] = float(g.get("weight") or 0)
        g["items"] = [{"ticker": str(i.get("ticker", "")).strip().upper(), "weight": float(i.get("weight") or 0)} for i in (g.get("items") or [])]
    cfg["groups"] = groups
    cfg["cash_reserve"] = float(cfg.get("cash_reserve") or 0)
    cfg["sell_plan"] = _parse_sell_plan(cfg.get("sell_plan"))
    return cfg


def _parse_sell_plan(raw: Any) -> List[Dict[str, Any]]:
    plan: List[Dict[str, Any]] = []
    for e in raw or []:
        if not isinstance(e, dict) or not str(e.get("ticker") or "").strip():
            raise ValueError(f"sell_plan: запись {e!r} должна быть словарём с непустым ticker")
        month = str(e.get("month") or "").strip()
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
            raise ValueError(f"sell_plan: месяц {month!r} должен быть вида YYYY-MM")
        share = e.get("share")
        plan.append({"ticker": str(e.get("ticker", "")).strip().upper(), "month": month, "share": 1.0 if share is None else float(share)})
    return plan


def current_key_rate(t0: date) -> Optional[float]:
    """Последняя известная ключевая ставка (доля): ЦБ, при ошибке сети — кэш bonds/key_rate.json, иначе None."""
    try:
        rows = moex_iss.fetch_key_rate(t0 - timedelta(days=60), t0)
        if rows:
            return float(rows[-1][1])
    except Exception as e:  # сеть/разбор: берём кэш
        warn(f"Ключевая ставка ЦБ недоступна ({e}); беру кэш")
    try:
        cached = read_json(moex_iss.bonds_dir() / "key_rate.json", [])
        if cached:
            return float(sorted(cached)[-1][1])
    except Exception:
        pass
    return None


def exit_step(rate: Optional[float], thresholds: List[float] = EXIT_THRESHOLDS) -> Tuple[int, Optional[float]]:
    """(число пройденных порогов, доля ставки к продаже или None). Порог пройден, если ставка <= порога."""
    if rate is None:
        return 0, None
    k = sum(1 for t in thresholds if rate <= t)
    return k, (EXIT_FRACTIONS[k] if k else None)


def exit_list(bet_bonds: List[Dict[str, Any]], fraction: float) -> List[Dict[str, Any]]:
    """Что продать, чтобы выйти из доли ставки: сверху по модифицированной дюрации; гасящиеся за MATURING_DAYS не берём.
    Количества кратны лоту (bet_bonds[i]["lot"], по умолчанию 1), последняя бумага продаётся частично."""
    t0 = today()
    elig = [b for b in bet_bonds if not (b.get("maturity") and (b["maturity"] - t0).days <= MATURING_DAYS)]
    need = fraction * sum(b["value_rub"] for b in elig)
    out: List[Dict[str, Any]] = []
    for b in sorted(elig, key=lambda x: -(x.get("duration_mod") or 0.0)):
        if need <= 1e-6:
            break
        lot = int(b.get("lot") or 1)
        whole = int(b["qty"]) // lot * lot
        if b["value_rub"] <= need + 1e-6:
            qty = whole
        else:
            qty = min(whole, int(math.floor(need / (b["price_rub"] * lot))) * lot) if b["price_rub"] > 0 else 0
        if qty <= 0:
            continue
        value = b["value_rub"] if qty == int(b["qty"]) else qty * b["price_rub"]
        out.append({"ticker": b["ticker"], "qty": qty, "value_rub": value})
        need -= value
    return out


def _frac_label(f: float) -> str:
    fr = Fraction(f).limit_denominator(12)
    return "всё" if fr >= 1 else f"{fr.numerator}/{fr.denominator}"


def _exit_table(lst: List[Dict[str, Any]]) -> str:
    if not lst:
        return "Продавать нечего — все бумаги ставки гасятся в течение года."
    return md_table(["Тикер", "Шт.", "~Сумма"], [[x["ticker"], f"{x['qty']:g}", fmt_money(x["value_rub"])] for x in lst])


def bet_block(store: Store, acc_id: str, cfg: Dict[str, Any], held: Dict[str, Dict[str, Any]], t0: date) -> str:
    """Блок «Ставка на ОФЗ»: стоимость, ключевая ставка, шаг выхода. Только печать, код ничего не продаёт."""
    bet_groups = [g for g in cfg["groups"] if g.get("role") == "bet"]
    if not bet_groups:
        return ""
    items: List[Dict[str, Any]] = []
    for g in bet_groups:
        for it in g["items"]:
            p = held.get(it["ticker"])
            if not p:
                continue
            price = instrument_price(store, it["ticker"], held)[0]
            a = bonds.analyze_bond(store, acc_id, p)
            ends = [d for d in (a["maturity"], a["call"]) if d]
            items.append({"ticker": it["ticker"], "qty": p["qty"], "lot": p["lot"], "price_rub": price or 0.0, "value_rub": p["value_rub"] or 0.0,
                          "duration_mod": a["duration_mod"], "maturity": min(ends) if ends else None})
    out = ["### Ставка на ОФЗ", f"Стоимость {fmt_money(sum(b['value_rub'] for b in items))}: "
           + (", ".join(f"{b['ticker']} {b['qty']:g} шт" for b in items) or "бумаг нет") + "."]
    rate = current_key_rate(t0)
    out.append("Ключевая ставка ЦБ: " + (f"{rate * 100:.2f}%" if rate is not None else "неизвестна") + ".")
    k, frac = exit_step(rate)
    if k < len(EXIT_THRESHOLDS):
        out.append(f"Следующий порог выхода: {EXIT_THRESHOLDS[k] * 100:.0f}% (ставка должна опуститься до него или ниже).")
    if k and frac is not None:
        out.append(f"Пройдено порогов: {k} (бумаги со сроком погашения/оферты до {MATURING_DAYS} дн. не продаём).")
        remain = 1.0
        for i in range(1, k + 1):
            remain *= 1 - EXIT_FRACTIONS[i]
        cumulative = 1 - remain
        if k == 1:
            out.append(f"шаг 1: продать {_frac_label(frac)}:\n" + _exit_table(exit_list(items, frac)))
        else:
            out.append(f"Если предыдущие шаги уже выполнены — шаг {k}: продать {_frac_label(frac)} остатка:\n" + _exit_table(exit_list(items, frac)))
            out.append(f"Если ни один шаг ещё не выполнялся — всего к продаже {_frac_label(cumulative)}:\n" + _exit_table(exit_list(items, cumulative)))
        out.append(f"Если шаг {k} уже выполнен — ничего не делать. Код состояние не хранит.")
    out.append("Код ничего не продаёт: решение и заявки — вручную.")
    return "\n".join(out)


def sell_block(cfg: Dict[str, Any], held: Dict[str, Dict[str, Any]], t0: date) -> str:
    """Блок «К продаже в этом месяце» из sell_plan: пункты текущего и прошлых месяцев, пока бумага ещё лежит в портфеле."""
    month = t0.strftime("%Y-%m")
    rows: List[List[Any]] = []
    for e in cfg.get("sell_plan") or []:
        p = held.get(e["ticker"])
        if e["month"] > month or not p:
            continue
        lot = p["lot"] or 1
        units = int(math.floor(e["share"] * p["qty"] / lot)) * lot
        price = (p["value_rub"] or 0.0) / p["qty"] if p["qty"] else 0.0
        rows.append([e["ticker"], f"{e['share'] * 100:.0f}%", f"{units:g}", fmt_money(units * price), "просрочено" if e["month"] < month else e["month"]])
    if not rows:
        return ""
    return "### К продаже в этом месяце\n" + md_table(["Тикер", "Доля", "Шт.", "~Сумма", "Срок"], rows) + "\nЗаявки код не выставляет."


def instrument_price(store: Store, ticker: str, held: Dict[str, Dict[str, Any]]) -> Tuple[Optional[float], int, str, Optional[str]]:
    """(цена 1 шт. в ₽, лот, название, uid) по тикеру — из портфеля или из справочника целевых бумаг."""
    if ticker in held:
        p = held[ticker]
        r = store.rate(p["price_currency"]) or 1.0
        return p["price"] * r + (p["nkd"] * r if p["type"] == "bond" else 0.0), p["lot"], p["name"], p["uid"]
    inst = store.targets_instruments.get(ticker)
    if not inst:
        for u, i in store.instruments.items():
            if (i.get("ticker") or "").upper() == ticker:
                inst = dict(i, uid=u)
                break
    if not inst:
        return None, 1, ticker, None
    uid = inst.get("uid")
    lp = store.last_prices.get(uid or "")
    if lp is None:
        return None, int(inst.get("lot") or 1), inst.get("name") or ticker, uid
    cur = (inst.get("currency") or "rub").lower()
    r = store.rate(cur) or 1.0
    if (inst.get("instrumentType") or "").lower() == "bond":
        nom, ncur = store.bond_nominal(uid or "")
        return lp / 100.0 * nom * (store.rate(ncur) or 1.0), 1, inst.get("name") or ticker, uid
    return lp * r, int(inst.get("lot") or 1), inst.get("name") or ticker, uid


def build(store: Store, acc_id: str, amount: float, targets_path: Path) -> Tuple[str, Dict[str, Any]]:
    cfg = load_targets(targets_path)
    acc = store.account(acc_id)
    pos = store.valued_positions(acc_id)
    held = {p["ticker"].upper(): p for p in pos}
    cash_rub = sum(c[2] or 0 for c in store.cash(acc_id))
    total_now = sum(p["value_rub"] or 0 for p in pos) + cash_rub
    invest = max(0.0, amount - cfg["cash_reserve"])
    out: List[str] = [f"## Размещение {fmt_money(amount)} · {acc.get('name') or acc_id}"]

    groups = cfg["groups"]
    gw = sum(g["weight"] for g in groups if g["role"] != "bet") or 1.0
    g_targets = {g["name"]: (0.0 if g["role"] == "bet" else g["weight"] / gw) for g in groups}
    g_current: Dict[str, float] = {}
    assigned = set()
    for g in groups:
        v = 0.0
        for it in g["items"]:
            p = held.get(it["ticker"])
            if p:
                v += p["value_rub"] or 0
                assigned.add(it["ticker"])
        g_current[g["name"]] = v
    other = sum((p["value_rub"] or 0) for t, p in held.items() if t not in assigned)
    g_current["Прочее (вне целей)"] = other + cash_rub
    g_targets_full = dict(g_targets)
    g_targets_full["Прочее (вне целей)"] = 0.0

    g_alloc = allocate(invest, g_current, g_targets_full)
    rows: List[List[Any]] = []
    plan: List[Dict[str, Any]] = []
    spent = 0.0
    missing: List[str] = []
    for g in groups:
        if g["role"] == "bet":
            continue  # ставка не докупается
        g_amt = g_alloc.get(g["name"], 0.0)
        iw = sum(i["weight"] for i in g["items"]) or 1.0
        i_targets = {i["ticker"]: i["weight"] / iw for i in g["items"]}
        i_current = {i["ticker"]: (held[i["ticker"]]["value_rub"] or 0) if i["ticker"] in held else 0.0 for i in g["items"]}
        i_alloc = allocate(g_amt, i_current, i_targets)
        for ticker, a in i_alloc.items():
            price, lot, name, uid = instrument_price(store, ticker, held)
            if not price:
                missing.append(ticker)
                continue
            lot_cost = price * lot
            lots = int(math.floor(a / lot_cost)) if lot_cost > 0 else 0
            cost = lots * lot_cost
            spent += cost
            plan.append({"group": g["name"], "ticker": ticker, "name": name, "lots": lots, "units": lots * lot, "lot": lot,
                         "price": price, "cost": cost, "want": a, "uid": uid})
    # остаток — докупаем по одному лоту туда, где недобор больше всего
    rest = invest - spent
    for _ in range(200):
        best = None
        for p in plan:
            short = p["want"] - p["cost"]
            lot_cost = p["price"] * p["lot"]
            if lot_cost <= rest and short > 0 and (best is None or short > best[0]):
                best = (short, p)
        if not best:
            break
        p = best[1]
        p["lots"] += 1
        p["units"] += p["lot"]
        p["cost"] += p["price"] * p["lot"]
        rest -= p["price"] * p["lot"]
        spent += p["price"] * p["lot"]

    total_after = total_now + amount
    for p in plan:
        after = ((held[p["ticker"]]["value_rub"] or 0) if p["ticker"] in held else 0.0) + p["cost"]
        rows.append([p["group"], p["ticker"], p["name"][:30], p["lots"], f"{p['units']:g}", fmt_money(p["price"], digits=2),
                     fmt_money(p["cost"]), f"{after / total_after * 100:.1f}%"])
    rows = [r for r in rows if r[3] > 0] or rows
    out.append(f"Сейчас портфель {fmt_money(total_now)}, после взноса {fmt_money(total_after)}. К размещению {fmt_money(invest)}"
               + (f" (резерв {fmt_money(cfg['cash_reserve'])})" if cfg["cash_reserve"] else "") + ".")
    out.append("\n" + md_table(["Группа", "Тикер", "Название", "Лотов", "Шт.", "Цена", "Сумма", "Доля после"], rows))
    out.append(f"\nИтого покупок {fmt_money(spent)}, остаётся деньгами {fmt_money(amount - spent)}.")
    g_rows = []
    for g in groups:
        cur = g_current[g["name"]]
        add = sum(p["cost"] for p in plan if p["group"] == g["name"])
        g_rows.append([g["name"], f"{g_targets[g['name']] * 100:.0f}%", f"{cur / total_now * 100:.1f}%" if total_now else "—",
                       f"{(cur + add) / total_after * 100:.1f}%", fmt_money(add)])
    g_rows.append(["Прочее (вне целей) + деньги", "0%", f"{g_current['Прочее (вне целей)'] / total_now * 100:.1f}%" if total_now else "—",
                   f"{(g_current['Прочее (вне целей)'] + amount - spent) / total_after * 100:.1f}%", "—"])
    out.append("\n### Доли по группам\n" + md_table(["Группа", "Цель", "Сейчас", "После", "Покупки"], g_rows))
    t0 = today()
    for block in (sell_block(cfg, held, t0), bet_block(store, acc_id, cfg, held, t0)):
        if block:
            out.append("\n" + block)
    if missing:
        out.append(f"\nНет цены для: {', '.join(missing)} — запусти `fetch.py --targets ~/.tinvest/targets.yaml`, чтобы подтянуть эти бумаги.")
    out.append("\nЭто план, а не заявки: цены — последние известные, облигации — с НКД, комиссии не учтены. Выставлять заявки — вручную или на ступени 3 с подтверждением.")
    return "\n".join(out), {"plan": plan, "spent": spent, "rest": amount - spent}
