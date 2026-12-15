#!/usr/bin/env python3
"""Алерты по ключевой ставке ЦБ для брифа: пороги выхода из ставки на длинные ОФЗ и серия повышений.

Состояние (какие пороги уже сработали, на какую дату отправлен алерт о повышениях) хранится в
<history>/key_rate_state.json. Первый запуск только запоминает пройденные пороги, не шумит.
Ничего не покупает и не продаёт.
"""
import copy
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import moex_iss  # noqa: E402
from common import read_json, warn, write_json  # noqa: E402

STEP_TEXT = {1: "продать 1/3 ставки на ОФЗ", 2: "продать 1/2 остатка ставки на ОФЗ", 3: "продать остаток ставки на ОФЗ"}
STATE_FILE = "key_rate_state.json"
LOOKBACK_DAYS = 400


def _pct(x: float) -> str:
    return f"{round(x * 100, 2):g}"


def _last_changes(rates: List[Tuple[str, float]]) -> List[Tuple[str, float]]:
    """Ряд (дата вступления, ставка) без подряд идущих повторов."""
    out: List[Tuple[str, float]] = []
    for d, r in rates:
        if not out or r != out[-1][1]:
            out.append((d, r))
    return out


def check(rates: List[Tuple[str, float]], thresholds: List[float], hikes_n: int,
          state: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    if not rates:
        return [], state
    st = copy.deepcopy(state)
    fired = list(st.get("fired") or [])
    rate = rates[-1][1]
    ordered = sorted(thresholds, reverse=True)
    alerts: List[str] = []
    if not st.get("initialized"):
        fired = [t for t in ordered if rate <= t]
        st["initialized"] = True
    else:
        for k, t in enumerate(ordered, start=1):
            if rate <= t and t not in fired:
                fired.append(t)
                alerts.append(f"Ключевая {rate:.2%} ≤ {t:.0%} — правило выхода: {STEP_TEXT[min(k, max(STEP_TEXT))]}, "
                              "начиная с самой длинной; список — report.py deploy")
    st["fired"] = fired
    if hikes_n > 0:
        changes = _last_changes(rates)
        tail = [r for _, r in changes[-(hikes_n + 1):]]
        last_date = changes[-1][0]  # ряд ЦБ ежедневный: ключ — дата изменения, не последняя дата ряда
        if len(tail) == hikes_n + 1 and all(b > a for a, b in zip(tail, tail[1:])) and st.get("hike_alerted_at") != last_date:
            alerts.append(f"Ключевая повышена {hikes_n} раза подряд ({_pct(tail[0])}% → {_pct(tail[-1])}%) — пересмотреть ставку на ОФЗ")
            st["hike_alerted_at"] = last_date
    return alerts, st


def run(cfg: dict, hdir: Path, t0: date) -> List[str]:
    thresholds = [float(x) for x in (cfg.get("key_rate_below") or [])]
    hikes_n = int(cfg.get("key_rate_hikes") or 0)
    if not thresholds and hikes_n == 0:
        return []
    try:
        rates = moex_iss.fetch_key_rate(t0 - timedelta(days=LOOKBACK_DAYS), t0)
    except Exception as e:  # noqa: BLE001
        warn(f"ключевая ставка недоступна, алерты по ставке пропущены: {e}")
        return []
    path = Path(hdir) / STATE_FILE
    alerts, st = check(rates, thresholds, hikes_n, read_json(path, {}) or {})
    if st:
        write_json(path, st)
    return alerts

