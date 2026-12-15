"""Сценарный расчёт капитала: старт + ежемесячный взнос + годовой вычет при постоянной доходности. Это не прогноз.

  python forecast.py --start 1000000 --monthly 30000 [--yearly-extra 50000] [--years 10]
                     [--rates 0.05 0.09 0.11] [--inflation 0.06] [--shock 0.35]
"""
from __future__ import annotations

import argparse
from typing import Sequence


def project(start: float, monthly: float, rate: float, years: int, yearly_extra: float = 0.0) -> float:
    """Капитал через years лет: взнос в конце каждого месяца, yearly_extra — в конце каждого года."""
    m = (1 + rate) ** (1 / 12) - 1
    value = start
    for month in range(1, years * 12 + 1):
        value = value * (1 + m) + monthly
        if month % 12 == 0:
            value += yearly_extra
    return value


def real_value(value: float, inflation: float, years: int) -> float:
    """Сумма в сегодняшних ценах."""
    return value / (1 + inflation) ** years


def rub(x: float) -> str:
    return f"{x:,.0f} ₽".replace(",", " ")


def build(start: float, monthly: float, yearly_extra: float, years: int, rates: Sequence[float],
          inflation: float, shock: float) -> str:
    put_in = monthly * 12 * years
    out = [f"Старт {rub(start)}, взнос {rub(monthly)}/мес, вычет {rub(yearly_extra)}/год, {years} лет.",
           f"Новых взносов {rub(put_in)}, вычетов {rub(yearly_extra * years)}; старт + взносы + вычеты "
           f"{rub(start + put_in + yearly_extra * years)}.", "",
           f"| Доходность | Без вычетов | С вычетами | С вычетами, в сегодняшних ценах ({inflation:.0%}) | С вычетами, падение {shock:.0%} в конце |",
           "| --- | --- | --- | --- | --- |"]
    for r in rates:
        plain = project(start, monthly, r, years)
        full = project(start, monthly, r, years, yearly_extra)
        out.append(f"| {r:.1%} | {rub(plain)} | {rub(full)} | {rub(real_value(full, inflation, years))} | {rub(full * (1 - shock))} |")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--monthly", type=float, required=True)
    ap.add_argument("--yearly-extra", type=float, default=0.0)
    ap.add_argument("--years", type=int, default=10)
    ap.add_argument("--rates", type=float, nargs="+", default=[0.05, 0.09, 0.11])
    ap.add_argument("--inflation", type=float, default=0.06)
    ap.add_argument("--shock", type=float, default=0.35)
    a = ap.parse_args()
    print(build(a.start, a.monthly, a.yearly_extra, a.years, a.rates, a.inflation, a.shock))


if __name__ == "__main__":
    main()
